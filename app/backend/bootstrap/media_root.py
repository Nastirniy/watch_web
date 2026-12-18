"""The media root must be there: a service never starts on an empty folder (owner, 2026-12-13; no FastAPI here).

The media directory (`storage.upload_path`) is a local disk or a mounted share (NFS/SMB). A share that is not
mounted leaves an empty mount point, and Docker used to create a missing host path as an empty directory: the app
would then write into it and every stored file would seem lost. In production the api and the media worker refuse
to start unless the directory is the real one.

The marker file `.watch-web-media-root` lives ON the media root, so an empty mount point never has it. A marker is
never enough on its own where it could have been written into the mount point itself, so it is written only by
`init-media-root` (a human, after mounting) and by the ADOPTION of a start, and adoption needs the database's word.
The rule (`inspect_media_root` reads, `verify_media_root` and `enforce_media_root` decide):

- `upload_path` must be an absolute path (the relative default means "not configured") that exists and is a
  directory; it is never created here. Reading it has a deadline (`DEADLINE_SECONDS`): a hung hard NFS mount
  answers "did not answer", it never hangs the start.
- the marker is a regular file; a directory (or anything else) of that name is refused.
- marker present: ok, the database is not asked.
- marker missing, the directory holds data (at least one entry that is not hidden, `_tmp` or `lost+found`; the
  marker's own `.tmp-` files are hidden): an install from before this check, or an unmounted mount point with
  leftovers, or a stale local copy. A SERVICE START (`adopt`) writes the marker (atomically, 0640, one WARNING)
  only when the database proves it is the real root: of the newest live media_files and user_guide_files rows older
  than `ROOT_MIN_AGE` (`ROOT_SAMPLE` of each kind; a row is committed before its file is moved into place, so a
  young one may have no file yet) at least one file is found at its path and more are found than are not (a deploy
  that stopped an upload mid-copy leaves one row without its file), by the path rule of services/backups/reconcile.
  An empty or stale folder has none of them and never proves. Data without proving rows, a folder that holds few of
  the files, and no rows at all (all archived counts too) are refused. Without `adopt` (every
  read-only check: the maintenance commands, `check-media-root` without `--adopt`) an unmarked folder is refused.
- marker missing and nothing else in the directory: refused. A new install, with an empty database, creates the
  marker once with `media_tools init-media-root` after the directory is mounted.
- the directory cannot be read (permissions, a stale NFS handle): refused with the errno name, never exception text.

Development (`app.environment` is not production) keeps creating the folder as before and checks nothing.
A refusal is `MediaRootError`, whose str() is the one line `MEDIA ROOT CHECK FAILED (<role>): ...`; the callers log it
and exit 3 (the api image's CMD runs `media_tools check-media-root --if-production --adopt` before uvicorn, the media
worker returns 3), as the schema check does.
"""
import asyncio
import errno
import os
import secrets
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Optional, TypeVar

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.tokens.signing import is_production
from app.backend.config import Settings
from app.backend.services.backups.reconcile import RootProof, newest_rows, proof_of
from app.backend.utils.logging_config import get_main_logger

_logger = get_main_logger()

MARKER_NAME = ".watch-web-media-root"
MARKER_TEXT = "watch-web media root: this file proves the directory is the real media directory, not an empty mount point\n"
MARKER_MODE = 0o640
# Entries that are not data besides every hidden name: the app's own temp folder and the file system's recovery folder
NOT_DATA = frozenset({"_tmp", "lost+found"})
DEADLINE_SECONDS = 10.0     # a read of the folder that takes longer is a hung mount

T = TypeVar("T")


class MediaRootState(str, Enum):
    MARKED = "marked"
    HOLDS_DATA = "holds_data"
    EMPTY = "empty"
    NOT_ABSOLUTE = "not_absolute"
    MISSING = "missing"
    NOT_DIRECTORY = "not_directory"
    MARKER_NOT_FILE = "marker_not_file"
    UNREADABLE = "unreadable"
    NO_ANSWER = "no_answer"


@dataclass(frozen=True)
class MediaRootStatus:
    path: str
    state: MediaRootState
    detail: str = ""    # the errno name of an unreadable folder

    @property
    def usable(self) -> bool:
        """The folder may be the root (an unmarked folder with data still needs its proof)"""
        return self.state in (MediaRootState.MARKED, MediaRootState.HOLDS_DATA)


class MediaRootError(RuntimeError):
    """The media root is not usable; str() is the one line for the log"""


def errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "OSError")


def with_deadline(work: Callable[[], T], seconds: Optional[float] = None) -> Optional[T]:
    """work() in a daemon thread; None when it has not answered in time (a hard NFS mount that hangs: the thread
    stays stuck, the process can still end)"""
    box: list[T] = []
    thread = threading.Thread(target=lambda: box.append(work()), daemon=True)
    thread.start()
    thread.join(DEADLINE_SECONDS if seconds is None else seconds)
    return box[0] if box else None


def _holds_data(root: Path) -> bool:
    with os.scandir(root) as entries:
        return any(not entry.name.startswith(".") and entry.name not in NOT_DATA for entry in entries)


def _inspect(upload_path: str) -> MediaRootStatus:
    if not upload_path or not os.path.isabs(upload_path):
        return MediaRootStatus(upload_path, MediaRootState.NOT_ABSOLUTE)
    root = Path(upload_path)
    try:
        if not root.is_dir():
            return MediaRootStatus(upload_path, MediaRootState.NOT_DIRECTORY if root.exists()
                                   else MediaRootState.MISSING)
        marker = root / MARKER_NAME
        if marker.is_file():
            return MediaRootStatus(upload_path, MediaRootState.MARKED)
        if marker.exists() or marker.is_symlink():
            return MediaRootStatus(upload_path, MediaRootState.MARKER_NOT_FILE)
        state = MediaRootState.HOLDS_DATA if _holds_data(root) else MediaRootState.EMPTY
        return MediaRootStatus(upload_path, state)
    except OSError as exc:
        return MediaRootStatus(upload_path, MediaRootState.UNREADABLE, errno_name(exc))


def inspect_media_root(upload_path: str) -> MediaRootStatus:
    """The state of the media root; reads only, changes nothing, answers within DEADLINE_SECONDS"""
    return with_deadline(lambda: _inspect(upload_path)) or MediaRootStatus(upload_path, MediaRootState.NO_ANSWER)


def has_marker(upload_path: str) -> bool:
    """Whether the marker (a regular file) is on the media root; False for anything that cannot be read"""
    try:
        return (Path(upload_path) / MARKER_NAME).is_file()
    except OSError:
        return False


def write_marker(root: Path) -> None:
    """Write the marker atomically: a temp file in the same folder, then os.replace (an OSError reaches the caller)"""
    temp = root / f"{MARKER_NAME}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(MARKER_TEXT)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, MARKER_MODE)
        os.replace(temp, root / MARKER_NAME)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def try_write_marker(root: Path) -> str:
    """write_marker without raising: "" when written, else the errno name (for with_deadline, whose None is a timeout)"""
    try:
        write_marker(root)
    except OSError as exc:
        return errno_name(exc)
    return ""


MOUNT_FIRST = ("Mount the media share FIRST: a marker written into an unmounted mount point would make the "
               "empty folder look real for good")
NEW_INSTALL = ("init-media-root is only for a new install with an empty database: docker compose run --rm api "
               "python -m app.backend.cli.media_tools init-media-root once the directory is mounted (--force after "
               "checking that this really is the media root)")


def _fix(role: str, status: MediaRootStatus) -> str:
    where = status.path or "<empty>"
    if status.state is MediaRootState.NOT_ABSOLUTE:
        return (f"storage.upload_path is {where!r}, not an absolute path: set MYSETTINGS_STORAGE__UPLOAD_PATH "
                f"(MEDIA_ROOT in .env) to the media directory")
    if status.state is MediaRootState.MISSING:
        return f"{where} does not exist (never created in production). Fix: create or mount the media directory. {MOUNT_FIRST}; {NEW_INSTALL}"
    if status.state is MediaRootState.NOT_DIRECTORY:
        return f"{where} is not a directory. Fix: set MEDIA_ROOT to the media directory"
    if status.state is MediaRootState.MARKER_NOT_FILE:
        return f"{where}/{MARKER_NAME} exists and is not a regular file. Fix: remove it and mount the right directory"
    if status.state is MediaRootState.UNREADABLE:
        return (f"{where} cannot be read ({status.detail}). Fix: check the mount (a stale network share) and the "
                f"permissions of the user {role} runs as")
    if status.state is MediaRootState.NO_ANSWER:
        return (f"{where} did not answer within {DEADLINE_SECONDS:.0f} s (a hung network mount?). Fix: check the "
                f"share and its mount, then start again")
    if status.state is MediaRootState.HOLDS_DATA:
        return (f"{where} has files but no {MARKER_NAME} file, and no database check was asked to adopt it. Fix: "
                f"start the api (its start checks the files against the database and writes the marker) or, "
                f"after checking that this is the media root, init-media-root --force")
    return (f"{where} is empty and has no {MARKER_NAME} file: the share is probably not mounted. {MOUNT_FIRST}; "
            f"{NEW_INSTALL}")


def refusal(role: str, status: MediaRootStatus) -> str:
    return f"MEDIA ROOT CHECK FAILED ({role}): {_fix(role, status)}"


def verify_media_root(upload_path: str, role: str) -> MediaRootStatus:
    """The read-only check: MediaRootError unless the root is usable AND marked. Never writes, never adopts, never
    asks the database"""
    status = inspect_media_root(upload_path)
    if status.state is not MediaRootState.MARKED:
        raise MediaRootError(refusal(role, status))
    return status


def require_media_root(settings: Settings, role: str) -> Optional[MediaRootStatus]:
    """verify_media_root in production, nothing elsewhere (the maintenance commands)"""
    if not is_production(settings):
        return None
    return verify_media_root(settings.storage.upload_path, role)


def unproven(role: str, upload_path: str, proof: RootProof) -> str:
    if not proof.has_rows:
        why = ("the database holds no live media_files or user_guide_files rows older than a few minutes (rows that "
               "are all archived count too), so nothing proves that this folder is the media root")
    else:
        total = proof.media_rows + proof.guide_rows
        why = (f"only {proof.present} of the newest {total} media and guide file rows have their file under it "
               f"({proof.missing} do not): either this is not the folder those rows were written to, or most of "
               f"their files are lost")
        if proof.denied:
            why += (f"; {proof.denied} could not be read (a permission problem: the user {role} runs as needs read "
                    f"access to the whole media root)")
    return (f"MEDIA ROOT CHECK FAILED ({role}): {upload_path} has files but no {MARKER_NAME} file, and {why}. "
            f"Fix: if the media share is not mounted, mount it first and start again. {NEW_INSTALL}")


def init_refusal(upload_path: str, proof: RootProof) -> str:
    return (f"MEDIA ROOT CHECK FAILED (init-media-root): the database holds media rows and only {proof.present} of "
            f"the newest {proof.media_rows + proof.guide_rows} have their file under {upload_path}: this is probably "
            f"not the folder they were written to. {MOUNT_FIRST}; init-media-root is for a new install with an "
            f"empty database, or with --force after checking that this really is the media root")


async def _default_session_maker() -> async_sessionmaker[AsyncSession]:     # replaced in tests
    from app.backend.database import get_session_maker
    return await get_session_maker()


async def prove_root(upload_path: str, role: str) -> RootProof:
    """The proof the newest live rows give for upload_path (MediaRootError when the database or disk does not answer)"""
    try:
        session_maker = await _default_session_maker()
        async with session_maker() as session:
            media, guides = await newest_rows(session)
    except (SQLAlchemyError, OSError) as exc:
        raise MediaRootError(f"MEDIA ROOT CHECK FAILED ({role}): the database cannot be read ({type(exc).__name__}), so "
                             f"the files under {upload_path} cannot be checked against it. Fix: check MariaDB and the "
                             f"MYSETTINGS_DATABASE__* values, then start again") from exc
    proof = await asyncio.to_thread(with_deadline, lambda: proof_of(Path(upload_path), media, guides))
    if proof is None:   # a hung mount: the daemon thread is left behind, nothing waits for it
        raise MediaRootError(refusal(role, MediaRootStatus(upload_path, MediaRootState.NO_ANSWER)))
    return proof


async def enforce_media_root(upload_path: str, role: str, *, adopt: bool) -> MediaRootStatus:
    """The check of a service start (adopt=True: an unmarked folder is adopted when the database proves it) or the
    read-only check (adopt=False); MediaRootError when the root is not usable"""
    status = await asyncio.to_thread(inspect_media_root, upload_path)
    if status.state is MediaRootState.MARKED:
        return status
    if status.state is not MediaRootState.HOLDS_DATA or not adopt:
        raise MediaRootError(refusal(role, status))
    proof = await prove_root(upload_path, role)
    if not proof.proven:
        raise MediaRootError(unproven(role, upload_path, proof))
    written = await asyncio.to_thread(with_deadline, lambda: try_write_marker(Path(upload_path)))
    if written is None:
        raise MediaRootError(refusal(role, MediaRootStatus(upload_path, MediaRootState.NO_ANSWER)))
    if written:
        raise MediaRootError(f"MEDIA ROOT CHECK FAILED ({role}): {upload_path} is the media root (the database says "
                             f"so) but the marker {MARKER_NAME} cannot be written there ({written}). Fix: "
                             f"write access for the user {role} runs as, or init-media-root --force")
    _logger.warning(f"Media root {upload_path}: no {MARKER_NAME} file yet; the newest {proof.media_rows} media and "
                    f"{proof.guide_rows} guide file rows are on disk (an install from before the marker): written")
    return MediaRootStatus(upload_path, MediaRootState.MARKED)


async def check_media_root(settings: Settings, role: str, *, adopt: bool = True) -> Optional[MediaRootStatus]:
    """Production: enforce_media_root over storage.upload_path; any other environment: nothing (None)"""
    if not is_production(settings):
        return None
    return await enforce_media_root(settings.storage.upload_path, role, adopt=adopt)


async def prove_media_root(upload_path: str, role: str) -> MediaRootStatus:
    """The proof alone (`check-media-root --prove`, release.sh before it switches a release): the same refusals as a
    start's adoption, nothing written. MARKED passes without the database; an unmarked folder with files needs the
    database's proof"""
    status = await asyncio.to_thread(inspect_media_root, upload_path)
    if status.state is MediaRootState.MARKED:
        return status
    if status.state is not MediaRootState.HOLDS_DATA:
        raise MediaRootError(refusal(role, status))
    proof = await prove_root(upload_path, role)
    if not proof.proven:
        raise MediaRootError(unproven(role, upload_path, proof))
    return status
