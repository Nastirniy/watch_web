"""Helpers shared by the media routes: lookups, access checks and file responses."""
import re
from pathlib import Path
from typing import Iterator, Optional, Tuple

from fastapi import Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import selectinload
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import ROOT
from app.backend.config import settings
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import Permissions
from app.backend.enums.media_types import Disposition
from app.backend.errors.problems import ApiError
from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.services.files.serve import (
    STORED_FILE_CACHE_CONTROL,
    accel_headers,
    file_headers,
    none_match,
    not_modified_headers,
)
from app.backend.services.files.store import upload_root
from app.backend.utils.columns import mapped_attribute
from app.backend.utils.row_locks import lock_first


def storage_root() -> Path:
    """The uploads root, absolute (services/files/store.py upload_root)"""
    return upload_root()


async def load_media_in_scope(session: AsyncSession, auth: AuthContext, media_id: int, *, lock: bool = False,
                              with_user: bool = False) -> Tuple[MediaFile, Optional[Observation]]:
    """The media file of a route that takes a media id, and its observation (None for old data without one), for a
    caller with media.view in effect where the media is. The answers are those of an observation by id (owner,
    2026-12-10; the routes of api/v1/observations.py), in their order:

    - existence first: an unknown id is 404 media_not_found;
    - then the scope, whatever the state of the row ("an outsider gets the same 403 whatever the row looks like"):
      media.view in effect at the post of the media's observation, otherwise the 403 of check_post
      (post_access_denied with the post_id, no_post_assigned). A media without an observation has no post: its node
      is the root and it needs media.view there, 403 permission_required_for_action (view_media), the answer its
      media.update and media.archive already give;
    - the state (an archived media, an archived observation) is the caller's to check, after every 403 of the route:
      get_viewable_media for the reads, observation_of_media and the route's own rule for the writes.

    lock=True locks the media row as the first statement of the write (utils/row_locks.py); with_user loads the
    uploader for the response model."""
    query = select(MediaFile).where(col(MediaFile.id) == media_id)
    if with_user:
        query = query.options(selectinload(mapped_attribute(MediaFile.user)))
    if lock:
        media_file = await lock_first(session, query)
    else:
        media_file = (await session.exec(query)).first()
    if media_file is None:
        raise ApiError(ErrorCode.MEDIA_NOT_FOUND)

    observation = None
    if media_file.observation_id is not None:
        observation = (await session.exec(
            select(Observation).where(col(Observation.id) == media_file.observation_id)
        )).first()

    if observation is None:
        AccessControlService.check_covers(auth, Permissions.MEDIA_VIEW, ROOT, "view_media")
    else:
        AccessControlService.check_post(auth, Permissions.MEDIA_VIEW, observation.post_id, "media")
    return media_file, observation


def observation_of_media(auth: AuthContext, observation: Optional[Observation]) -> Observation:
    """The live observation of a media the caller has media.view for (load_media_in_scope); a state check, so it
    comes after the 403 checks of the route. An archived one is 404 media_observation_not_found only where the
    caller sees archived observations (observation.view and observation.archive in effect at the post, the rule of
    the observation lists), the same for media without an observation (the caller holds media.view at the root);
    for everyone else an archived observation is not there, as on the observation routes (404 for an unknown and
    an archived one alike), and neither is its media: 404 media_not_found."""
    if observation is None:
        raise ApiError(ErrorCode.MEDIA_OBSERVATION_NOT_FOUND)
    if observation.is_deleted:
        if all(auth.has_at_post(permission, observation.post_id)
               for permission in (Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_ARCHIVE)):
            raise ApiError(ErrorCode.MEDIA_OBSERVATION_NOT_FOUND)
        raise ApiError(ErrorCode.MEDIA_NOT_FOUND)
    return observation


def sees_archived_media(auth: AuthContext, observation: Optional[Observation]) -> bool:
    """media.archive is in effect where the media is (the post of its observation, the root without one): the rule
    of include_deleted on the lists (archived_scope), for a write other than archive / restore that takes an
    archived row"""
    if observation is None:
        return auth.has_at_root(Permissions.MEDIA_ARCHIVE)
    return auth.has_at_post(Permissions.MEDIA_ARCHIVE, observation.post_id)


async def get_viewable_media(session: AsyncSession, auth: AuthContext, media_id: int, *,
                             with_user: bool = False) -> Tuple[MediaFile, Observation]:
    """The media file of a read route and its live observation: load_media_in_scope (404 for an unknown id, 403
    without media.view in effect where the media is), then the state: an archived media is 404 media_not_found for
    every reader, then observation_of_media. Nothing about the file (ETag, 304, the bytes) is answered before."""
    media_file, observation = await load_media_in_scope(session, auth, media_id, with_user=with_user)
    if media_file.is_deleted:
        raise ApiError(ErrorCode.MEDIA_NOT_FOUND)
    return media_file, observation_of_media(auth, observation)


_SINGLE_RANGE = re.compile(r"^bytes\s*=\s*(\d*)\s*-\s*(\d*)$", re.IGNORECASE)
_CHUNK = 256 * 1024


def parse_byte_range(header: Optional[str], size: int) -> Optional[Tuple[int, int]]:
    """Inclusive (first, last) byte of the one range a Range header asks for (RFC 9110, section 14).

    None: serve the whole file with 200, because there is no header, its unit is not bytes, the syntax is invalid
    (also a last byte before the first) or it lists several ranges (a multipart answer is not offered, which the
    RFC allows). Unsatisfiable (first byte past the end, an empty suffix, an empty file): ApiError 416.
    """
    if not header:
        return None
    match = _SINGLE_RANGE.match(header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        return None
    first, last = match.group(1), match.group(2)
    unsatisfiable = ApiError(
        ErrorCode.RANGE_NOT_SATISFIABLE, headers={"Content-Range": f"bytes */{size}"}, size_bytes=size,
    )
    if not first:  # suffix: the last N bytes
        count = int(last)
        if count == 0 or size == 0:
            raise unsatisfiable
        return max(0, size - count), size - 1
    start = int(first)
    if last and int(last) < start:
        return None
    if start >= size:
        raise unsatisfiable
    return start, min(int(last), size - 1) if last else size - 1


def _read_range(path: Path, start: int, length: int) -> Iterator[bytes]:
    """Chunks of a file part; the file is never read whole into memory"""
    with open(path, "rb") as handle:
        handle.seek(start)
        while length > 0:
            chunk = handle.read(min(_CHUNK, length))
            if not chunk:
                return
            length -= len(chunk)
            yield chunk


def if_none_match_of(request: Request) -> Optional[str]:
    """If-None-Match of the request as one value: repeated lines are one list (RFC 9110 section 5.3)"""
    return ", ".join(request.headers.getlist("if-none-match")) or None


def stored_file_response(path: Path, *, content_type: str, filename: str, disposition: Disposition, etag: Optional[str],
                         range_header: Optional[str], if_none_match: Optional[str] = None,
                         missing: ErrorCode = ErrorCode.MEDIA_FILE_MISSING) -> Response:
    """The one answer for a stored file under the uploads root (services/files/serve.py has its headers): behind
    nginx X-Accel-Redirect (nginx serves it, Range included, and adds the safety headers itself), otherwise the API
    streams it and answers a single byte range itself (parse_byte_range); a 206 keeps every header.

    The API decides whether the file is there, also before handing it to nginx: otherwise nginx answered its own
    404 page instead of the problem `missing` (tests/media/test_media_download.py).

    The API answers If-None-Match itself, for an existing file, before Range (RFC 9110 section 13.2.2): a match is a
    304 with the ETag and the file is not handed to nginx, which cannot give it (its not_modified filter runs before
    the add_header that sets the API's ETag). The caller has checked access first: the ETag is the hash of the file."""
    headers = file_headers(content_type=content_type, filename=filename, disposition=disposition, etag=etag)
    root = storage_root()
    if not path.is_file():
        raise ApiError(missing)
    if none_match(if_none_match, etag):
        return Response(status_code=304, headers=not_modified_headers(etag))

    if settings.storage.enable_nginx:
        try:
            relative = path.resolve().relative_to(root).as_posix()
        except ValueError as exc:
            raise ApiError(ErrorCode.MEDIA_PATH_UNRESOLVED) from exc
        return Response(content=b"", status_code=200, headers=accel_headers(headers, relative))

    size = path.stat().st_size
    byte_range = parse_byte_range(range_header, size)
    headers["Cache-Control"] = STORED_FILE_CACHE_CONTROL
    headers["Accept-Ranges"] = "bytes"
    if byte_range is None:
        start, length, status_code = 0, size, 200
    else:
        start, last = byte_range
        length, status_code = last - start + 1, 206
        headers["Content-Range"] = f"bytes {start}-{last}/{size}"
    headers["Content-Length"] = str(length)
    return StreamingResponse(
        _read_range(path, start, length), status_code=status_code, headers=headers,
    )


def original_file_response(media_file: MediaFile, disposition: Disposition, range_header: Optional[str] = None,
                           if_none_match: Optional[str] = None) -> Response:
    """The original of a media file (download: attachment, stream: inline) under its original name and stored type"""
    response = stored_file_response(
        media_file.resolve_path(storage_root()), content_type=media_file.mime_type,
        filename=media_file.original_filename, disposition=disposition, etag=media_file.file_hash,
        range_header=range_header, if_none_match=if_none_match,
    )
    # sha256 of the file (the stream location of nginx-app.conf answers it from here)
    response.headers["X-File-Hash"] = media_file.file_hash
    return response


def source_file_exists(media_file: MediaFile) -> bool:
    """The file imgproxy renders the thumbnail from (the image or the poster) is on disk"""
    source = media_file.thumbnail_source_path
    if not source:
        return False
    return (storage_root() / source).is_file()
