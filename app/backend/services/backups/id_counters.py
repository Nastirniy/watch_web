"""After a restore: no id that names a file or a folder on disk is handed out again.

A restore raises every AUTO_INCREMENT past the replaced data (spec 8.1), which it reads from the live database. A
live database that is lost or empty (a disaster recovery) has nothing to read, and the tables come back with the
backup's counters: a new media file, guide or certificate would get the id of a lost row whose files are still on
disk, and meet them (the same stored name, an old poster, another person's package folder).

The files are what is left of the lost ids, so they are read instead (disk_ids): only names the application writes
itself, matched whole, never a guess from a name that merely looks like a number:

- media_files: an original <YYYY>/<MM>/<DD>/obs_<observation_id>/<id>_<16 hex><ext> (services/media/manager.py),
  a poster _derived/posters/<id // 1000>/<id>.jpg, a storyboard folder _derived/storyboards/<id // 1000>/<id>/
- observations: the obs_<id> folder of an original
- user_guides, user_guide_files: _guides/<guide_id>/<file_id>/ (services/files/store.py)
- users, user_certificates: <store_dir>/<user_id>/<certificate_id>/ (services/certificates/user_certificates.py)

and the same names where the reconcile tool moved them aside (_orphaned/<time>/..., <store_dir>/.quarantine/<time>/):
a file brought back by hand must not meet a new row either. An id of a lost row that left no such name (an image
has no poster, a user no package) cannot be known and may be handed out again; nothing on disk is keyed by it.

The counter of a table is only ever raised, to the highest id on disk plus one, and only when it is not above it
already: after an ordinary rollback the restore has raised them and this finds nothing to do. It runs in
cli/restore_reconcile (the api container: the backup tool's container sees neither the media nor the PKI
directory), with --apply, before anything is moved.

What stops it (blocks; the run then moves nothing, so that no new row can meet a file):
- a folder that cannot be read: a share that is not mounted or not readable must not read as "no ids on disk". The
  media directory or the PKI store missing or unreadable always; any other folder that cannot be listed (one
  WARNING each, a line of the report) unless --allow-unreadable says to go on with what could be read. A mount
  point with nothing mounted is an empty folder and reads fine: that case is caught by the rows (reconcile.py,
  _absent_files: the database holds files and none of them is on disk).
- a raise of more than MAX_ID_JUMP ids at once: a counter cannot be lowered again, and one file with a planted
  name (2000000000_<hex>.jpg) would spend the ids of a table. --allow-large-id-jump is the operator saying that
  the files are right. A raise that would leave fewer than two ids (above MAX_ID - 1) is never done.
- the ALTER TABLE itself (IdCounterRefused): it waits at most LOCK_WAIT_SECONDS for the table (an open transaction
  of a running api holds it) and is then refused by the database. Counters of tables raised before the refused
  one stay raised (each ALTER commits by itself; a counter only goes up, which costs nothing), nothing is moved.
"""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Protocol

import sqlalchemy as sa
from loguru import logger
from sqlalchemy.exc import DBAPIError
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
# The most ids one run gives up without --allow-large-id-jump (far above what a server makes between two backups)
MAX_ID_JUMP = 1_000_000
# How long the ALTER TABLE waits for the table's metadata lock before the database refuses it
LOCK_WAIT_SECONDS = 5
_logger = logger.bind(module="backups")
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


class IdCounterRefused(Exception):
    """The database did not raise the counter of table (reason: short text for the CLI, no SQL); nothing changed"""

    def __init__(self, table: str, reason: str):
        super().__init__(f"the id counter of {table} was not raised: {reason}")
        self.table = table
        self.reason = reason


@dataclass
class DiskIds:
    """What the names on disk say: table -> the highest id; the folders that could not be listed (unreadable: each
    logged once) and those of them that stop the run whatever the flags (blocking: the media directory, the
    store)"""
    highest: dict[str, int] = field(default_factory=dict)
    unreadable: list[str] = field(default_factory=list)
    blocking: list[str] = field(default_factory=list)


class IdCounters(Protocol):
    """The AUTO_INCREMENT counters of the database the reconcile tool works on"""

    async def next_ids(self) -> dict[str, int]:
        """table -> the id its next row gets, for every table with such a counter"""

    async def raise_to(self, table: str, next_id: int) -> None:
        """The next row of table gets next_id (only ever called with a higher value); IdCounterRefused when the
        database does not do it"""


def _plain_id(name: str) -> Optional[int]:
    """The id a name is, written as the application writes it (digits, no leading zero, an INTEGER); else None"""
    if not name.isascii() or not name.isdigit() or name.startswith("0"):
        return None
    value = int(name)
    return value if value <= MAX_ID else None


def _seen(highest: dict[str, int], table: str, value: Optional[int]) -> None:
    if value is not None and 0 < value <= MAX_ID and value > highest.get(table, 0):
        highest[table] = value


def _entries(found: DiskIds, folder: Path, required: bool = False) -> list[os.DirEntry[str]]:
    """What is directly in folder, by name. A folder that is not there holds nothing, unless it is required (the
    media directory, the store). One that cannot be listed is logged once and remembered"""
    try:
        with os.scandir(folder) as listing:
            return sorted(listing, key=lambda entry: entry.name)
    except (FileNotFoundError, NotADirectoryError) as exc:
        if not required:
            return []
        reason = type(exc).__name__
    except OSError as exc:
        reason = type(exc).__name__
    _logger.warning(f"Reconcile: {folder} could not be listed ({reason}): the ids of its files are not known")
    found.unreadable.append(str(folder))
    if required:
        found.blocking.append(str(folder))
    return []


def _dirs(found: DiskIds, folder: Path, required: bool = False) -> list[Path]:
    return [Path(entry.path) for entry in _entries(found, folder, required) if entry.is_dir()]


def _files(found: DiskIds, folder: Path) -> list[str]:
    return [entry.name for entry in _entries(found, folder) if entry.is_file()]


def _originals(found: DiskIds, days: list[Path]) -> None:
    """<YYYY>/<MM>/<DD>/obs_<observation_id>/<media_id>_<16 hex><ext>, from the <YYYY> folders in days down"""
    levels = days
    for pattern in _DATE_DIRS[1:]:
        levels = [child for folder in levels for child in _dirs(found, folder) if pattern.match(child.name)]
    for day in levels:
        for folder in _dirs(found, day):
            match = _OBSERVATION_DIR.match(folder.name)
            if match is None or f"obs_{int(match.group(1)):03d}" != folder.name:
                continue
            _seen(found.highest, OBSERVATIONS, int(match.group(1)))
            for name in _files(found, folder):
                original = _ORIGINAL.match(name)
                if original is not None:
                    _seen(found.highest, MEDIA_FILES, int(original.group(1)))


def _derived(found: DiskIds, base: Path) -> None:
    """Posters <bucket>/<id>.jpg and storyboard folders <bucket>/<id>/, the bucket being id // 1000"""
    for bucket in _dirs(found, base / POSTER_DIR):
        for name in _files(found, bucket):
            media_id = _plain_id(name[:-4]) if name.endswith(".jpg") else None
            if media_id is not None and f"{media_id // 1000:03d}" == bucket.name:
                _seen(found.highest, MEDIA_FILES, media_id)
    for bucket in _dirs(found, base / STORYBOARD_DIR):
        for folder in _dirs(found, bucket):
            media_id = _plain_id(folder.name)
            if media_id is not None and f"{media_id // 1000:03d}" == bucket.name:
                _seen(found.highest, MEDIA_FILES, media_id)


def _pairs(found: DiskIds, outer_dirs: list[Path], outer: str, inner: str) -> None:
    """<outer id>/<inner id>/ among outer_dirs: guides with their files, users with their certificate packages"""
    for folder in outer_dirs:
        outer_id = _plain_id(folder.name)
        if outer_id is None:
            continue
        _seen(found.highest, outer, outer_id)
        for child in _dirs(found, folder):
            _seen(found.highest, inner, _plain_id(child.name))


def disk_ids(upload_path: Path, store_dir: Optional[Path]) -> DiskIds:
    """The highest id a file or folder on disk carries, per table (module docstring); a table without one is left
    out. Reads names only, changes nothing"""
    found = DiskIds()
    _derived(found, upload_path)
    bases = [(upload_path, True), *((base, False) for base in _dirs(found, upload_path / ORPHANED_DIR))]
    for base, required in bases:
        _originals(found, [child for child in _dirs(found, base, required=required)
                           if _DATE_DIRS[0].match(child.name)])
        _pairs(found, _dirs(found, base / GUIDES_DIR), USER_GUIDES, USER_GUIDE_FILES)
    if store_dir is not None:
        _pairs(found, _dirs(found, store_dir, required=True), USERS, USER_CERTIFICATES)
        for base in _dirs(found, store_dir / QUARANTINE_DIR):
            _pairs(found, _dirs(found, base), USERS, USER_CERTIFICATES)
    return found


def needed_raises(on_disk: Mapping[str, int], next_ids: Mapping[str, int]) -> tuple[IdRaise, ...]:
    """The counters that would hand out an id found on disk. A table the database does not have (or that has no
    counter) is left out: there is nothing to raise"""
    return tuple(IdRaise(table=table, highest_on_disk=on_disk[table], next_id=next_ids[table])
                 for table in sorted(on_disk) if table in next_ids and on_disk[table] >= next_ids[table])


def blocks(found: DiskIds, raises: tuple[IdRaise, ...], allow_large_jump: bool,
           allow_unreadable: bool = False) -> tuple[str, ...]:
    """Why the run must not go on (module docstring), one line each; empty: it may"""
    lines = [f"{folder} cannot be read: the ids of its files are not known (is the directory mounted?)"
             for folder in found.blocking]
    if not allow_unreadable:
        lines += [f"{folder} cannot be listed: the ids of its files are not known; fix its permissions, or run "
                  f"again with --allow-unreadable to go on with what could be read"
                  for folder in found.unreadable if folder not in found.blocking]
    for item in raises:
        jump = item.raised_to - item.next_id
        if item.raised_to > MAX_ID - 1:
            lines.append(f"{item.table}: an id on disk ({item.highest_on_disk}) leaves no id above it; find the "
                         f"file or folder of that name and remove it if it is not ours")
        elif jump > MAX_ID_JUMP and not allow_large_jump:
            lines.append(f"{item.table}: raising the counter from {item.next_id} to {item.raised_to} gives up "
                         f"{jump} ids (more than {MAX_ID_JUMP}) and cannot be undone; check the file or folder of "
                         f"id {item.highest_on_disk}, then run again with --allow-large-id-jump")
    return tuple(lines)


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
        # DDL: MariaDB commits the open transaction first, so the plan's reads hold no lock on the table. The wait
        # for the metadata lock is bounded: an open transaction of a running api would hold the tool for an hour
        # (lock_wait_timeout), and the files must not be moved while the counter is not raised
        connection = await self.session.connection()
        before = (await connection.execute(sa.text("SELECT @@SESSION.lock_wait_timeout"))).scalar_one()
        await connection.execute(sa.text(f"SET SESSION lock_wait_timeout = {LOCK_WAIT_SECONDS}"))
        try:
            await connection.execute(sa.text(f"ALTER TABLE {quote(table)} AUTO_INCREMENT = {int(next_id)}"))
        except DBAPIError as exc:
            number = exc.orig.args[0] if exc.orig is not None and exc.orig.args else None
            _logger.error(f"Reconcile: ALTER TABLE {table} AUTO_INCREMENT refused (database error {number})")
            # The short timeout stays on this connection: the tool ends after a refusal
            await self.session.rollback()
            raise IdCounterRefused(
                table, f"the database refused the ALTER TABLE (error {number}"
                       f"{f': the table stayed locked for {LOCK_WAIT_SECONDS} s; stop the api and the worker' if number == 1205 else ''})"
            ) from exc
        await connection.execute(sa.text(f"SET SESSION lock_wait_timeout = {int(before)}"))


def counters_of(session: AsyncSession) -> Optional[IdCounters]:
    """The counters of the session's database; None where they are not MariaDB's (sqlite: nothing to raise)"""
    return MariaDbCounters(session) if session.get_bind().dialect.name in ("mysql", "mariadb") else None
