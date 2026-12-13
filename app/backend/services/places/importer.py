"""Load a codifier edition into the places table (cli places import).

Upsert by code, never a delete: a new code is inserted; a changed name, category or parent is updated in place (the id
is kept, so posts stay bound and show the new name at once); a code missing from the edition is archived (posts may
point at it); a code that is back is restored. Rows added by hand (source manual) keep their names and ids; only their
denormalised ancestors follow a move of the unit they sit under. The ancestors of every row are computed from its
parent's, so a moved subtree is recomputed whole.

Transactions (MariaDB with innodb_snapshot_isolation; the API stays live): the existing rows are read once in their own
transaction, then the rows of the edition go in batches of BATCH_SIZE, one transaction per batch that only writes (a
batch inserts its rows depth by depth, because a child needs the id of a parent inserted in the same batch), then one
transaction writes the edition's counts, the audit row and the dictionary.changed event. The edition row is written
first with counts {"pending": true}: its unique file hash keeps two imports of the same file apart, and a load that
died half way is finished by running the same file again (every step is idempotent; the second run reports only its
own work). The same file after a finished load is a no-op: already_loaded.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.audit import AuditEvent
from app.backend.enums.events import Dictionary
from app.backend.enums.general import PlaceLevel, PlaceSource
from app.backend.models.place import Place, PlaceEdition
from app.backend.services.audit import create_audit_log
from app.backend.services.events.publish import publish_dictionary_changed
from app.backend.services.places.codifier import CodifierRow, check_codifier_rows
from app.backend.services.places.names import clean_place_name, normalise_place_name
from app.backend.utils.columns import select_columns
from app.backend.utils.db_errors import is_unique_violation

BATCH_SIZE = 2000
SessionMaker = async_sessionmaker[AsyncSession]


class EditionBusyError(Exception):
    """Another import of the same file is running (its edition row exists and was refused a second time)"""


@dataclass(frozen=True)
class EditionCounts:
    added: int = 0
    renamed: int = 0
    moved: int = 0
    recategorised: int = 0
    archived: int = 0
    restored: int = 0
    unchanged: int = 0
    already_loaded: bool = False
    dry_run: bool = False

    def stored(self) -> Dict[str, int]:
        """What place_editions.counts holds"""
        return {"added": self.added, "renamed": self.renamed, "moved": self.moved,
                "recategorised": self.recategorised, "archived": self.archived, "restored": self.restored}


@dataclass
class _Known:
    """One row of places as the load sees it (shared by id and by code; changed in place as the load goes)"""
    id: int
    level: str
    category: Optional[str]
    name: str
    parent_id: Optional[int]
    ancestors: tuple[Optional[int], Optional[int], Optional[int], Optional[int]]   # oblast, raion, hromada, settlement
    is_deleted: bool
    edition_id: Optional[int]
    source: str


class _Tally:
    def __init__(self) -> None:
        self.added = self.renamed = self.moved = self.recategorised = self.archived = self.restored = 0
        self.unchanged = 0


def _ancestors(parent: Optional[_Known]) -> tuple[Optional[int], Optional[int], Optional[int], Optional[int]]:
    """oblast, raion, hromada, settlement ids of a row under parent: the parent's own id sits in its own level's slot"""
    if parent is None:
        return (None, None, None, None)
    oblast, raion, hromada, settlement = parent.ancestors
    if parent.level == PlaceLevel.OBLAST.value:
        oblast = parent.id
    elif parent.level == PlaceLevel.RAION.value:
        raion = parent.id
    elif parent.level == PlaceLevel.HROMADA.value:
        hromada = parent.id
    elif parent.level == PlaceLevel.SETTLEMENT.value:
        settlement = parent.id
    return (oblast, raion, hromada, settlement)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _load_known(session_maker: SessionMaker) -> tuple[Dict[int, _Known], Dict[str, _Known]]:
    by_id: Dict[int, _Known] = {}
    by_code: Dict[str, _Known] = {}
    async with session_maker() as session:
        found = await session.exec(select_columns(
            Place.id, Place.code, Place.level, Place.category, Place.name, Place.parent_id, Place.oblast_id,
            Place.raion_id, Place.hromada_id, Place.settlement_id, Place.is_deleted, Place.edition_id, Place.source))
        for (place_id, code, level, category, name, parent_id, oblast_id, raion_id, hromada_id, settlement_id,
             is_deleted, edition_id, source) in found.all():
            known = _Known(id=place_id, level=level, category=category, name=name, parent_id=parent_id,
                           ancestors=(oblast_id, raion_id, hromada_id, settlement_id), is_deleted=bool(is_deleted),
                           edition_id=edition_id, source=source)
            by_id[place_id] = known
            if code is not None:
                by_code[code] = known
        await session.commit()
    return by_id, by_code


async def _open_edition(session_maker: SessionMaker, order_number: str, edition_date: date, file_name: str,
                        file_sha256: str) -> Optional[int]:
    """The id of the edition row to load into (new, or the pending one of a load that died); None: the file was
    loaded completely before"""
    async with session_maker() as session:
        existing = (await session.exec(select(PlaceEdition).where(col(PlaceEdition.file_sha256) == file_sha256))).first()
        await session.commit()
    if existing is not None:
        return existing.id if existing.counts.get("pending") else None
    try:
        async with session_maker() as session:
            edition = PlaceEdition(order_number=order_number, edition_date=edition_date, file_name=file_name,
                                   file_sha256=file_sha256, counts={"pending": True})
            session.add(edition)
            await session.flush()
            edition_id = edition.id
            await session.commit()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise EditionBusyError("this file is being loaded by another run") from exc
    return edition_id


def _depths(batch: Sequence[CodifierRow]) -> List[List[CodifierRow]]:
    """The rows of a batch grouped so that a row comes after its parent when the parent is in the same batch"""
    depth: Dict[str, int] = {}
    groups: Dict[int, List[CodifierRow]] = {}
    for row in batch:
        level = depth[row.parent_code] + 1 if row.parent_code in depth else 0
        depth[row.code] = level
        groups.setdefault(level, []).append(row)
    return [groups[level] for level in sorted(groups)]


class _Loader:
    def __init__(self, by_id: Dict[int, _Known], by_code: Dict[str, _Known], edition_id: int, dry_run: bool) -> None:
        self.by_id, self.by_code, self.edition_id, self.dry_run = by_id, by_code, edition_id, dry_run
        self.tally = _Tally()
        self.fake_ids = 0

    def parent_of(self, row: CodifierRow) -> Optional[_Known]:
        return self.by_code[row.parent_code] if row.parent_code is not None else None

    async def apply(self, session: Optional[AsyncSession], batch: Sequence[CodifierRow]) -> None:
        updates: List[Dict[str, Any]] = []
        refreshed: List[int] = []
        for group in _depths(batch):
            created: List[tuple[CodifierRow, Place, tuple[Optional[int], ...]]] = []
            for row in group:
                self._classify(row, updates, refreshed, created)
            if created and session is not None:
                session.add_all(place for _, place, _ in created)
                await session.flush()
            for row, place, ancestors in created:
                place_id = place.id if session is not None else self._fake_id()
                known = _Known(id=place_id, level=row.level.value, category=row.category.value,
                               name=clean_place_name(row.name), parent_id=place.parent_id,
                               ancestors=(ancestors[0], ancestors[1], ancestors[2], ancestors[3]), is_deleted=False,
                               edition_id=self.edition_id, source=PlaceSource.CODIFIER.value)
                self.by_code[row.code] = known
                self.by_id[place_id] = known
        if session is None:
            return
        if updates:
            await session.exec(update(Place), params=updates)
        if refreshed:
            await session.exec(update(Place).where(col(Place.id).in_(refreshed)).values(edition_id=self.edition_id))

    def _fake_id(self) -> int:
        self.fake_ids -= 1
        return self.fake_ids

    def _classify(self, row: CodifierRow, updates: List[Dict[str, Any]], refreshed: List[int],
                  created: List[tuple[CodifierRow, Place, tuple[Optional[int], ...]]]) -> None:
        parent = self.parent_of(row)
        parent_id = parent.id if parent is not None else None
        ancestors = _ancestors(parent)
        name = clean_place_name(row.name)
        known = self.by_code.get(row.code)
        if known is None:
            self.tally.added += 1
            created.append((row, Place(
                code=row.code, level=row.level.value, category=row.category.value, name=name,
                name_search=normalise_place_name(name), parent_id=parent_id, oblast_id=ancestors[0],
                raion_id=ancestors[1], hromada_id=ancestors[2], settlement_id=ancestors[3],
                source=PlaceSource.CODIFIER.value, edition_id=self.edition_id), ancestors))
            return
        changed = False
        if known.name != name:
            self.tally.renamed += 1
            changed = True
        if known.parent_id != parent_id:
            self.tally.moved += 1
            changed = True
        if known.category != row.category.value:
            self.tally.recategorised += 1
            changed = True
        if known.is_deleted:
            self.tally.restored += 1
            changed = True
        if not changed:
            self.tally.unchanged += 1
        if changed or known.ancestors != ancestors or known.level != row.level.value:
            updates.append({
                "id": known.id, "name": name, "name_search": normalise_place_name(name),
                "category": row.category.value, "level": row.level.value, "parent_id": parent_id,
                "oblast_id": ancestors[0], "raion_id": ancestors[1], "hromada_id": ancestors[2],
                "settlement_id": ancestors[3], "is_deleted": False, "edition_id": self.edition_id,
                "updated_at": _now()})
        elif known.edition_id != self.edition_id:
            refreshed.append(known.id)
        known.name, known.parent_id, known.category, known.level = name, parent_id, row.category.value, row.level.value
        known.ancestors, known.is_deleted, known.edition_id = ancestors, False, self.edition_id


async def _finish(session_maker: SessionMaker, edition_id: int, order_number: str, edition_date: date,
                  counts: EditionCounts) -> None:
    """The edition's counts, the audit row and the event: one transaction"""
    async with session_maker() as session:
        edition = (await session.exec(select(PlaceEdition).where(col(PlaceEdition.id) == edition_id))).one()
        edition.counts = counts.stored()
        session.add(edition)
        await create_audit_log(
            session, AuditEvent.PLACE_IMPORT,
            params={"order_number": order_number, "edition_date": edition_date.isoformat(), **counts.stored()})
        await session.flush()
        publish_dictionary_changed(session, Dictionary.PLACES)
        await session.commit()


async def import_edition(session_maker: SessionMaker, rows: Sequence[CodifierRow], *, order_number: str,
                         edition_date: date, file_name: str, file_sha256: str, dry_run: bool) -> EditionCounts:
    """Load the rows of one edition (see the module). dry_run reads the same way and writes nothing. The rows are
    checked first (CodifierFormatError): a parent is a row of the edition and comes before its children."""
    check_codifier_rows(list(rows))
    if dry_run:
        async with session_maker() as session:
            loaded = (await session.exec(select(PlaceEdition).where(col(PlaceEdition.file_sha256) == file_sha256))).first()
            await session.commit()
        if loaded is not None and not loaded.counts.get("pending"):
            return EditionCounts(already_loaded=True, dry_run=True)
        edition_id = loaded.id if loaded is not None else 0
    else:
        opened = await _open_edition(session_maker, order_number, edition_date, file_name, file_sha256)
        if opened is None:
            return EditionCounts(already_loaded=True)
        edition_id = opened

    by_id, by_code = await _load_known(session_maker)
    loader = _Loader(by_id, by_code, edition_id, dry_run)
    for start in range(0, len(rows), BATCH_SIZE):
        batch = rows[start:start + BATCH_SIZE]
        if dry_run:
            await loader.apply(None, batch)
            continue
        async with session_maker() as session:
            await loader.apply(session, batch)
            await session.commit()

    present = {row.code for row in rows}
    vanished = sorted(known.id for code, known in by_code.items() if code not in present and not known.is_deleted)
    loader.tally.archived = len(vanished)
    if not dry_run:
        for start in range(0, len(vanished), BATCH_SIZE):
            async with session_maker() as session:
                await session.exec(update(Place).where(col(Place.id).in_(vanished[start:start + BATCH_SIZE]))
                                   .values(is_deleted=True, updated_at=_now()))
                await session.commit()
        await _follow_manual_places(session_maker, by_id)

    tally = loader.tally
    counts = EditionCounts(added=tally.added, renamed=tally.renamed, moved=tally.moved,
                           recategorised=tally.recategorised, archived=tally.archived, restored=tally.restored,
                           unchanged=tally.unchanged, dry_run=dry_run)
    if not dry_run:
        await _finish(session_maker, edition_id, order_number, edition_date, counts)
    return counts


async def _follow_manual_places(session_maker: SessionMaker, by_id: Dict[int, _Known]) -> None:
    """A place added by hand keeps its name and id; its ancestors follow the unit it sits under"""
    updates: List[Dict[str, Any]] = []
    for known in sorted(by_id.values(), key=lambda item: item.id):
        if known.source != PlaceSource.MANUAL.value:
            continue
        parent = by_id.get(known.parent_id) if known.parent_id is not None else None
        ancestors = _ancestors(parent)
        if ancestors != known.ancestors:
            known.ancestors = ancestors
            updates.append({"id": known.id, "oblast_id": ancestors[0], "raion_id": ancestors[1],
                            "hromada_id": ancestors[2], "settlement_id": ancestors[3], "updated_at": _now()})
    for start in range(0, len(updates), BATCH_SIZE):
        async with session_maker() as session:
            await session.exec(update(Place), params=updates[start:start + BATCH_SIZE])
            await session.commit()
