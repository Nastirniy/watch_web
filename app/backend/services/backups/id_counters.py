"""After a restore: no id that names a file or a folder on disk is handed out again.

A restore raises every AUTO_INCREMENT past the replaced data (spec 8.1), which it reads from the live database. A
live database that is lost or empty (a disaster recovery) has nothing to read, and the tables come back with the
backup's counters: a new media file, guide or certificate would get the id of a lost row whose files are still on
disk, and meet them (the same stored name, an old poster, another person's package folder).

The files are what is left of the lost ids, so they are read instead (disk_ids): only names the application writes
itself, matched whole, never a guess from a name that merely looks like a number:

- media_files: an original <YYYY>/<MM>/<DD>/obs_<observation_id>/<id>_<16 hex><ext> (services/media_manager.py),
  a poster _derived/posters/<id // 1000>/<id>.jpg, a storyboard folder _derived/storyboards/<id // 1000>/<id>/
- observations: the obs_<id> folder of an original
- user_guides, user_guide_files: _guides/<guide_id>/<file_id>/ (services/files/store.py)
- users, user_certificates: <store_dir>/<user_id>/<certificate_id>/ (services/certificates.py)

and the same names where the reconcile tool moved them aside (_orphaned/<time>/..., <store_dir>/.quarantine/<time>/):
a file brought back by hand must not meet a new row either. An id of a lost row that left no such name (an image
has no poster, a user no package) cannot be known and may be handed out again; nothing on disk is keyed by it.

The counter of a table is only ever raised, to the highest id on disk plus one, and only when it is not above it
already: after an ordinary rollback the restore has raised them and this finds nothing to do. It runs in
cli/restore_reconcile (the api container: the backup tool's container sees neither the media nor the PKI
directory), with --apply, before anything is moved.
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Protocol

import sqlalchemy as sa
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.models.media import POSTER_DIR
from app.backend.models.storyboard import STORYBOARD_DIR
from app.backend.services.backups.schemas import AUTO_INCREMENTS, quote
from app.backend.services.files.store import GUIDES_DIR, ORPHANED_DIR

MEDIA_FILES = "media_files"
OBSERVATIONS = "observations"
USER_GUIDES = "user_guides"
USER_GUIDE_FILES = "user_guide_files"
USERS = "users"
USER_CERTIFICATES = "user_certificates"

QUARANTINE_DIR = ".quarantine"
MAX_ID = 2 ** 31 - 1        # the ids are INTEGER: a larger number in a name is not one of ours
_ORIGINAL = re.compile(r"^([1-9][0-9]*)_[0-9a-f]{16}(\.[^/\\]*)?$")
_OBSERVATION_DIR = re.compile(r"^obs_([0-9]{3,})$")
_DATE_DIRS = (re.compile(r"^[0-9]{4}$"), re.compile(r"^[0-9]{2}$"), re.compile(r"^[0-9]{2}$"))


@dataclass(frozen=True)
class IdRaise:
    """The counter of table would hand out next_id, and a file or folder on disk carries the id highest_on_disk,
    which is not below it: the counter goes to highest_on_disk + 1"""
    table: str
    highest_on_disk: int
    next_id: int

    @property
    def raised_to(self) -> int:
        return self.highest_on_disk + 1


class IdCounters(Protocol):
    """The AUTO_INCREMENT counters of the database the reconcile tool works on"""

    async def next_ids(self) -> dict[str, int]:
        """table -> the id its next row gets, for every table with such a counter"""

    async def raise_to(self, table: str, next_id: int) -> None:
        """The next row of table gets next_id (only ever called with a higher value)"""


def _plain_id(name: str) -> Optional[int]:
    """The id a name is, written as the application writes it (digits, no leading zero, an INTEGER); else None"""
    if not name.isascii() or not name.isdigit() or name.startswith("0"):
        return None
    value = int(name)
    return value if value <= MAX_ID else None


def _seen(highest: dict[str, int], table: str, value: Optional[int]) -> None:
    if value is not None and 0 < value <= MAX_ID and value > highest.get(table, 0):
        highest[table] = value


def _dirs(folder: Path) -> list[Path]:
    """The folders directly in folder; none when it is no folder or cannot be listed (it is then not ours to read)"""
    try:
        return sorted(entry for entry in folder.iterdir() if entry.is_dir())
    except OSError:
        return []


def _files(folder: Path) -> list[str]:
    try:
        return sorted(entry.name for entry in os.scandir(folder) if entry.is_file())
    except OSError:
        return []


def _originals(base: Path, highest: dict[str, int]) -> None:
    """<base>/<YYYY>/<MM>/<DD>/obs_<observation_id>/<media_id>_<16 hex><ext>"""
    levels = [base]
    for pattern in _DATE_DIRS:
        levels = [child for folder in levels for child in _dirs(folder) if pattern.match(child.name)]
    for day in levels:
        for folder in _dirs(day):
            match = _OBSERVATION_DIR.match(folder.name)
            if match is None or f"obs_{int(match.group(1)):03d}" != folder.name:
                continue
            _seen(highest, OBSERVATIONS, int(match.group(1)))
            for name in _files(folder):
                original = _ORIGINAL.match(name)
                if original is not None:
                    _seen(highest, MEDIA_FILES, int(original.group(1)))


def _derived(base: Path, highest: dict[str, int]) -> None:
    """Posters <bucket>/<id>.jpg and storyboard folders <bucket>/<id>/, the bucket being id // 1000"""
    for bucket in _dirs(base / POSTER_DIR):
        for name in _files(bucket):
            media_id = _plain_id(name[:-4]) if name.endswith(".jpg") else None
            if media_id is not None and f"{media_id // 1000:03d}" == bucket.name:
                _seen(highest, MEDIA_FILES, media_id)
    for bucket in _dirs(base / STORYBOARD_DIR):
        for folder in _dirs(bucket):
            media_id = _plain_id(folder.name)
            if media_id is not None and f"{media_id // 1000:03d}" == bucket.name:
                _seen(highest, MEDIA_FILES, media_id)


def _pairs(base: Path, outer: str, inner: str, highest: dict[str, int]) -> None:
    """<base>/<outer id>/<inner id>/: guides with their files, users with their certificate packages"""
    for folder in _dirs(base):
        outer_id = _plain_id(folder.name)
        if outer_id is None:
            continue
        _seen(highest, outer, outer_id)
        for child in _dirs(folder):
            _seen(highest, inner, _plain_id(child.name))


def disk_ids(upload_path: Path, store_dir: Optional[Path]) -> dict[str, int]:
    """table -> the highest id a file or folder on disk carries (module docstring); a table without one is left
    out. Reads names only, changes nothing"""
    highest: dict[str, int] = {}
    _derived(upload_path, highest)
    for base in (upload_path, *_dirs(upload_path / ORPHANED_DIR)):
        _originals(base, highest)
        _pairs(base / GUIDES_DIR, USER_GUIDES, USER_GUIDE_FILES, highest)
    if store_dir is not None:
        for base in (store_dir, *_dirs(store_dir / QUARANTINE_DIR)):
            _pairs(base, USERS, USER_CERTIFICATES, highest)
    return highest


def needed_raises(on_disk: Mapping[str, int], next_ids: Mapping[str, int]) -> tuple[IdRaise, ...]:
    """The counters that would hand out an id found on disk. A table the database does not have (or that has no
    counter) is left out: there is nothing to raise"""
    return tuple(IdRaise(table=table, highest_on_disk=on_disk[table], next_id=next_ids[table])
                 for table in sorted(on_disk) if table in next_ids and on_disk[table] >= next_ids[table])


class MariaDbCounters:
    """IdCounters of the database a session is connected to (MariaDB / MySQL)"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def next_ids(self) -> dict[str, int]:
        connection = await self.session.connection()
        schema = (await connection.execute(sa.text("SELECT DATABASE()"))).scalar_one()
        rows = (await connection.execute(AUTO_INCREMENTS, {"schema": schema})).all()
        return {name: int(next_id) for name, next_id, _ in rows if next_id is not None}

    async def raise_to(self, table: str, next_id: int) -> None:
        # DDL: MariaDB commits the open transaction first, so the plan's reads hold no lock on the table
        connection = await self.session.connection()
        await connection.execute(sa.text(f"ALTER TABLE {quote(table)} AUTO_INCREMENT = {int(next_id)}"))


def counters_of(session: AsyncSession) -> Optional[IdCounters]:
    """The counters of the session's database; None where they are not MariaDB's (sqlite: nothing to raise)"""
    return MariaDbCounters(session) if session.get_bind().dialect.name in ("mysql", "mariadb") else None
