"""One writer at a time: every command that writes the backup directory or restores holds .state/lock"""
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from app.backend.services.backups.catalog import STATE_DIR
from app.backend.services.backups.failures import BackupFailure
from app.backend.services.backups.manifest import DIR_MODE, PRIVATE_MODE

LOCK_FILE = "lock"

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def exclusive_lock(path: Path, busy: Callable[[], Exception]) -> Iterator[None]:
    """Hold an exclusive lock on the file path (created 0600 when missing, never removed); raise busy() at once when
    another process holds it. The lock goes with the process, so a crash never leaves it held"""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, PRIVATE_MODE)
    try:
        if not _try_lock(fd):
            raise busy()
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


@contextmanager
def writer_lock(directory: Path) -> Iterator[None]:
    """Hold the lock of directory; BackupFailure("busy") at once when another command holds it"""
    state = directory / STATE_DIR
    state.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    with exclusive_lock(state / LOCK_FILE, lambda: BackupFailure("busy")):
        yield
