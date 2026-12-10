"""The archive files of purged audit rows: what a purge removes is written here first (services/audit/retention.py).

One folder per purge under audit.archive_dir, <YYYYMMDDTHHMMSSZ>-<category> (a second one of the same second gets
-2, -3, ...):
- rows.jsonl.gz: one JSON object per removed row, every column as stored, in id order;
- manifest.json: what the file holds (category, cutoff, row count, the first and last id), its sha256 and size, the
  migration revision of the database, written last.

A folder is written as .tmp-<name> and renamed when both files are complete and flushed: a folder without the prefix
is a finished archive, a .tmp- one is what a killed run left (never read, safe to remove). Folders 0700, files 0600:
the rows hold ip addresses, usernames and session ids, and only the user of the audit-purge tool service reads them.
No database, no FastAPI.
"""
import gzip
import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Dict, Iterator, List, Mapping, Optional, Self, Union

FORMAT_VERSION = 1
ROWS_FILE = "rows.jsonl.gz"
MANIFEST_FILE = "manifest.json"
TMP_PREFIX = ".tmp-"
DIR_MODE = 0o700
FILE_MODE = 0o600
CHUNK = 1024 * 1024
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"

Directory = Union[str, Path]


@dataclass(frozen=True)
class ArchiveManifest:
    """manifest.json of one archive"""
    format_version: int
    name: str
    category: str
    cutoff: str                 # ISO 8601, UTC: the rows are older than this
    row_count: int
    min_id: int
    max_id: int
    file: str
    size_bytes: int
    sha256: str                 # of the file as it lies on disk (the gzip)
    schema_revision: Optional[str]
    created_at: str             # ISO 8601, UTC


def _plain(value: object) -> object:
    """A column value as JSON: datetimes and dates as ISO 8601, bytes as hex"""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _free_name(directory: Path, stamp: datetime, category: str) -> str:
    base = f"{stamp.strftime(STAMP_FORMAT)}-{category}"
    name, n = base, 1
    while (directory / name).exists() or (directory / (TMP_PREFIX + name)).exists():
        n += 1
        name = f"{base}-{n}"
    return name


def _fsync_directory(path: Path) -> None:
    """The rename of a folder is durable once its parent is flushed (not on Windows: a directory cannot be opened)"""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class ArchiveWriter:
    """Writes one archive: add() every row in id order, then finish() names the folder. Leaving the block without
    finish() (an error) removes the unfinished folder.

        with ArchiveWriter(directory, category, stamp) as archive:
            archive.add(row) ...
            manifest = archive.finish(cutoff=..., schema_revision=...)
    """

    def __init__(self, directory: Directory, category: str, stamp: datetime) -> None:
        self.directory = Path(directory)
        self.category = category
        self.stamp = stamp
        self.name = ""
        self.row_count = 0
        self.min_id: Optional[int] = None
        self.max_id: Optional[int] = None
        self._tmp: Optional[Path] = None
        self._raw: Optional[Any] = None
        self._rows: Optional[gzip.GzipFile] = None
        self._finished = False

    def __enter__(self) -> Self:
        self.directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        self.name = _free_name(self.directory, self.stamp, self.category)
        self._tmp = self.directory / (TMP_PREFIX + self.name)
        self._tmp.mkdir(mode=DIR_MODE)
        fd = os.open(self._tmp / ROWS_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                     FILE_MODE)
        self._raw = os.fdopen(fd, "wb")
        self._rows = gzip.GzipFile(fileobj=self._raw, mode="wb", mtime=0)
        return self

    def add(self, row: Mapping[str, Any]) -> None:
        if self._rows is None:
            raise RuntimeError("unreachable: add() outside the with block")
        row_id = int(row["id"])
        if self.max_id is not None and row_id <= self.max_id:
            raise ValueError(f"audit row {row_id} after {self.max_id}: an archive is written in id order")
        line = json.dumps(dict(row), default=_plain, ensure_ascii=False, separators=(",", ":"))
        self._rows.write(line.encode("utf-8") + b"\n")
        self.row_count += 1
        self.min_id = row_id if self.min_id is None else self.min_id
        self.max_id = row_id

    def _close_rows(self) -> None:
        if self._rows is not None:
            self._rows.close()
            self._rows = None
        if self._raw is not None:
            self._raw.flush()
            os.fsync(self._raw.fileno())
            self._raw.close()
            self._raw = None

    def finish(self, *, cutoff: datetime, schema_revision: Optional[str]) -> ArchiveManifest:
        """Close the rows file, write the manifest and give the folder its name; the archive is complete after it"""
        if self._tmp is None or self.min_id is None or self.max_id is None:
            raise RuntimeError("unreachable: an archive is finished inside its block, with at least one row")
        self._close_rows()
        rows_path = self._tmp / ROWS_FILE
        manifest = ArchiveManifest(
            format_version=FORMAT_VERSION, name=self.name, category=self.category, cutoff=cutoff.isoformat(),
            row_count=self.row_count, min_id=self.min_id, max_id=self.max_id, file=ROWS_FILE,
            size_bytes=rows_path.stat().st_size, sha256=sha256_of(rows_path), schema_revision=schema_revision,
            created_at=self.stamp.isoformat())
        fd = os.open(self._tmp / MANIFEST_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(asdict(manifest), f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        _fsync_directory(self._tmp)
        os.replace(self._tmp, self.directory / self.name)
        _fsync_directory(self.directory)
        self._finished = True
        return manifest

    def __exit__(self, exc_type: Optional[type[BaseException]], exc: Optional[BaseException],
                 traceback: Optional[TracebackType]) -> None:
        if self._finished or self._tmp is None:
            return
        # cleanup on any failure: the unfinished folder holds nothing a finished archive lacks
        try:
            self._close_rows()
        finally:
            for name in (ROWS_FILE, MANIFEST_FILE):
                path = self._tmp / name
                if path.exists():
                    path.unlink()
            if self._tmp.exists():
                self._tmp.rmdir()


def read_manifest(folder: Directory) -> ArchiveManifest:
    """The manifest of an archive folder (ValueError: not a manifest of this format; OSError: no such file)"""
    with open(Path(folder) / MANIFEST_FILE, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or data.get("format_version") != FORMAT_VERSION:
        raise ValueError(f"{folder}: not an audit archive manifest of format {FORMAT_VERSION}")
    try:
        return ArchiveManifest(**data)
    except TypeError as exc:
        raise ValueError(f"{folder}: not an audit archive manifest") from exc


def read_archive(folder: Directory) -> Iterator[Dict[str, Any]]:
    """The rows of an archive, in id order, one at a time"""
    with gzip.open(Path(folder) / ROWS_FILE, "rt", encoding="utf-8") as f:
        for line in f:
            yield json.loads(line)


def list_archives(directory: Directory) -> List[ArchiveManifest]:
    """The finished archives of the directory, oldest first; unfinished folders and anything else are left out"""
    root = Path(directory)
    if not root.is_dir():
        return []
    manifests = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.name.startswith(TMP_PREFIX) or not (folder / MANIFEST_FILE).is_file():
            continue
        try:
            manifests.append(read_manifest(folder))
        except ValueError:
            continue
    return manifests


def verify_archive(folder: Directory) -> bool:
    """The rows file is the one its manifest describes: the sha256, and the rows it holds (count, ids, order)"""
    path = Path(folder)
    try:
        manifest = read_manifest(path)
        if sha256_of(path / manifest.file) != manifest.sha256:
            return False
        ids = [int(row["id"]) for row in read_archive(path)]
    except (OSError, ValueError, KeyError, EOFError):
        return False
    return (len(ids) == manifest.row_count and ids == sorted(set(ids)) and bool(ids)
            and (ids[0], ids[-1]) == (manifest.min_id, manifest.max_id))
