"""Temporary files of the observation report: where they live, how one is created and how leftovers are swept.

A report is written to <storage.temp_path>/reports/report_<id>.xlsx, streamed and removed by the request. A worker
killed in the middle (out of memory, a missed ping) leaves its file: the media worker and
`media_tools sweep-report-temp` remove files of that name older than REPORT_MAX_AGE_SECONDS. No FastAPI here."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Optional

from app.backend.utils.logging_config import get_logger

_logger = get_logger(__name__)

REPORT_DIR_NAME = "reports"
REPORT_DIR_MODE = 0o700
REPORT_FILE_MODE = 0o600
# A report is built in seconds and streamed in minutes at most: a file this old belongs to a process that is gone
REPORT_MAX_AGE_SECONDS = 3600
_REPORT_NAME = re.compile(r"report_[0-9a-f]{32}\.xlsx")
_CREATE_FLAGS = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)


@dataclass(frozen=True)
class ReportSweep:
    files: int
    bytes: int
    skipped: int = 0


def report_directory(temp_path: str | Path) -> Path:
    """The folder of the report files under the temp path (created, 0700, when missing; blocking)"""
    folder = Path(temp_path) / REPORT_DIR_NAME
    os.makedirs(folder, mode=REPORT_DIR_MODE, exist_ok=True)
    return folder


def is_report_name(name: str) -> bool:
    return _REPORT_NAME.fullmatch(name) is not None


def create_report_file(path: Path) -> BinaryIO:
    """A new file at path, 0600 whatever the umask, failing when it exists (blocking)"""
    descriptor = os.open(path, _CREATE_FLAGS, REPORT_FILE_MODE)
    return os.fdopen(descriptor, "wb")


def sweep_report_temp(temp_path: str | Path, max_age_seconds: float = REPORT_MAX_AGE_SECONDS,
                      now: Optional[float] = None) -> ReportSweep:
    """Remove report files not modified for max_age_seconds from <temp_path>/reports: regular files of the report
    name only, a link is never followed. A file that cannot be removed is logged, counted and left; a missing folder
    is nothing to do (blocking)"""
    folder = Path(temp_path) / REPORT_DIR_NAME
    cutoff = (time.time() if now is None else now) - max_age_seconds
    files = freed = skipped = 0
    try:
        entries = list(os.scandir(folder))
    except FileNotFoundError:
        return ReportSweep(0, 0)
    except OSError as exc:
        _logger.warning(f"report temp sweep: cannot read {folder}: {exc!r}")
        return ReportSweep(0, 0, 1)
    for entry in entries:
        if not is_report_name(entry.name):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            info = entry.stat(follow_symlinks=False)
            if info.st_mtime >= cutoff:
                continue
            os.unlink(entry.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            skipped += 1
            _logger.warning(f"report temp sweep: skipped {entry.path}: {exc!r}")
            continue
        files += 1
        freed += info.st_size
    return ReportSweep(files, freed, skipped)
