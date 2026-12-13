"""The media root must be there: a service never starts on an empty folder (owner, 2026-12-13; no FastAPI here).

The media directory (`storage.upload_path`) is a local disk or a mounted share (NFS/SMB). A share that is not
mounted leaves an empty mount point, and Docker used to create a missing host path as an empty directory: the app
would then write into it and every stored file would seem lost. In production the api and the media worker refuse
to start unless the directory is the real one.

The marker file `.watch-web-media-root` lives ON the media root, so an empty mount point never has it. The rule
(`inspect_media_root`, pure of side effects):

- `upload_path` must be an absolute path (the relative default means "not configured") that exists and is a
  directory; it is never created here.
- marker present: ok.
- marker missing and the directory holds data (at least one entry other than `_tmp`, which the app creates itself,
  and `lost+found`, which a file system creates itself): an install from before this release, or a share that was
  just restored; the marker is written (atomically, 0640) with one WARNING line and the start goes on.
- marker missing and nothing else in the directory (empty, or only `_tmp` / `lost+found`): refused. A new install
  creates the marker once with `media_tools init-media-root`, after the directory is mounted.
- the directory cannot be read (permissions, a stale NFS handle): refused with the errno name, never exception text.

Development (`app.environment` is not production) keeps creating the folder as before and checks nothing.
A refusal is `MediaRootError`, whose str() is the one line `MEDIA ROOT CHECK FAILED (<role>): ...`; the callers log it
and exit 3 (the api image's CMD runs `media_tools check-media-root --if-production` before uvicorn, the media worker
returns 3), as the schema check does.
"""
import errno
import os
import secrets
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from app.backend.auth.token_signing import is_production
from app.backend.config import Settings
from app.backend.utils.logging_config import get_main_logger

_logger = get_main_logger()

MARKER_NAME = ".watch-web-media-root"
MARKER_TEXT = "watch-web media root: this file proves the directory is the real media directory, not an empty mount point\n"
MARKER_MODE = 0o640
# Entries that are not data: the app's own temp folder and the file system's recovery folder
NOT_DATA = frozenset({"_tmp", "lost+found"})


class MediaRootState(str, Enum):
    MARKED = "marked"
    HOLDS_DATA = "holds_data"
    EMPTY = "empty"
    NOT_ABSOLUTE = "not_absolute"
    MISSING = "missing"
    NOT_DIRECTORY = "not_directory"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class MediaRootStatus:
    path: str
    state: MediaRootState
    detail: str = ""    # the errno name of an unreadable folder

    @property
    def usable(self) -> bool:
        """The start may go on (an unmarked folder with data still needs its marker written)"""
        return self.state in (MediaRootState.MARKED, MediaRootState.HOLDS_DATA)


class MediaRootError(RuntimeError):
    """The media root is not usable; str() is the one line for the log"""


def errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "OSError")


def _holds_data(root: Path) -> bool:
    with os.scandir(root) as entries:
        return any(entry.name not in NOT_DATA for entry in entries)


def inspect_media_root(upload_path: str) -> MediaRootStatus:
    """The state of the media root; reads only, changes nothing"""
    if not upload_path or not os.path.isabs(upload_path):
        return MediaRootStatus(upload_path, MediaRootState.NOT_ABSOLUTE)
    root = Path(upload_path)
    try:
        if not root.is_dir():
            return MediaRootStatus(upload_path, MediaRootState.NOT_DIRECTORY if root.exists()
                                   else MediaRootState.MISSING)
        if (root / MARKER_NAME).exists():
            return MediaRootStatus(upload_path, MediaRootState.MARKED)
        state = MediaRootState.HOLDS_DATA if _holds_data(root) else MediaRootState.EMPTY
        return MediaRootStatus(upload_path, state)
    except OSError as exc:
        return MediaRootStatus(upload_path, MediaRootState.UNREADABLE, errno_name(exc))


def has_marker(upload_path: str) -> bool:
    """Whether the marker is on the media root (False for anything that cannot be read)"""
    try:
        return (Path(upload_path) / MARKER_NAME).exists()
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


def _fix(role: str, status: MediaRootStatus) -> str:
    where = status.path or "<empty>"
    create = ("a new install creates the marker once, after the directory is mounted: docker compose run --rm api "
              "python -m app.backend.cli.media_tools init-media-root")
    if status.state is MediaRootState.NOT_ABSOLUTE:
        return (f"storage.upload_path is {where!r}, not an absolute path: set MYSETTINGS_STORAGE__UPLOAD_PATH "
                f"(MEDIA_ROOT in .env) to the media directory")
    if status.state is MediaRootState.MISSING:
        return (f"{where} does not exist (never created in production). Fix: create or mount the media directory; "
                f"{create}")
    if status.state is MediaRootState.NOT_DIRECTORY:
        return f"{where} is not a directory. Fix: set MEDIA_ROOT to the media directory"
    if status.state is MediaRootState.UNREADABLE:
        return (f"{where} cannot be read ({status.detail}). Fix: check the mount (a stale network share) and the "
                f"permissions of the user {role} runs as")
    return (f"{where} is empty and has no {MARKER_NAME} file: the share is probably not mounted. Fix: mount the "
            f"media share; {create}")


def refusal(role: str, status: MediaRootStatus) -> str:
    return f"MEDIA ROOT CHECK FAILED ({role}): {_fix(role, status)}"


def enforce_media_root(upload_path: str, role: str) -> MediaRootStatus:
    """The check itself, whatever the environment: MediaRootError when unusable; an unmarked folder with data gets
    its marker (one WARNING line)"""
    status = inspect_media_root(upload_path)
    if not status.usable:
        raise MediaRootError(refusal(role, status))
    if status.state is MediaRootState.HOLDS_DATA:
        try:
            write_marker(Path(upload_path))
        except OSError as exc:
            raise MediaRootError(f"MEDIA ROOT CHECK FAILED ({role}): {upload_path} holds files but the marker "
                                 f"{MARKER_NAME} cannot be written there ({errno_name(exc)}). Fix: write access "
                                 f"for the user {role} runs as, or create it once: media_tools init-media-root") from exc
        _logger.warning(f"Media root {upload_path}: no {MARKER_NAME} file yet and the directory holds files "
                        f"(an install from before the marker): written")
        return MediaRootStatus(upload_path, MediaRootState.MARKED)
    return status


def check_media_root(settings: Settings, role: str) -> Optional[MediaRootStatus]:
    """Production: enforce_media_root over storage.upload_path; any other environment: nothing (None)"""
    if not is_production(settings):
        return None
    return enforce_media_root(settings.storage.upload_path, role)
