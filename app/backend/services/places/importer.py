"""Load a codifier edition into the places table (cli places import).

Upsert by code, never a delete: a new code is inserted; a changed name, category or parent is updated in place (the id
is kept, so posts stay bound and show the new name at once); a code missing from the edition is archived (posts may
point at it); a code that is back is restored. Rows added by hand (source manual) keep their names and ids. The
ancestors of every row are computed from its parent's, so a moved subtree is recomputed whole; at the end the
ancestors of the rows no edition row feeds (a place added by hand, an archived place) follow their stored parent.

Refusals (ImportRefusedError, nothing written; the CLI exits 2): an edition that would archive more than
max(MIN_ARCHIVE_LIMIT, 1 percent of the live codifier rows) places, or any oblast-level place, unless the caller
states the number it accepts (allow_archive, at least the number the dry run prints); an edition dated before the
latest finished one unless allow_older; another edition pending (finish it with its own file, or abandon_edition).

Concurrency (MariaDB with innodb_snapshot_isolation; the API stays live; two imports may be started at once): a run
claims its edition row with the conditional-UPDATE lease of the project (claim_token, claimed_until, renewed in the
transaction of every batch); a run that cannot claim raises EditionBusyError. The batch transaction writes the
places first and the edition row last, by id and token: a run that lost its lease rolls its batch back. The existing
rows are read once in their own transaction, then the rows of the edition go in batches of BATCH_SIZE (a batch inserts
its rows depth by depth, because a child needs the id of a parent inserted in the same batch), each batch adds its
counts to the edition's counts in its own transaction, then one transaction that starts with the conditional UPDATE
that finishes the edition writes the audit row and the dictionary.changed event. A load that died is finished by
running the same file again (its lease expires after LEASE_SECONDS, a failure inside the process releases it at
once); the counts of the finished edition are those of one run. The same file after a finished load is a no-op:
already_loaded.
"""
import secrets
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.audit import AuditEvent
from app.backend.enums.events import Dictionary
from app.backend.enums.general import PlaceCategory, PlaceLevel, PlaceSource
from app.backend.models.place import Place, PlaceEdition
from app.backend.services.audit import create_audit_log
from app.backend.services.events.publish import publish_dictionary_changed
from app.backend.services.places.codifier import CodifierRow, check_codifier_rows
from app.backend.services.places.names import clean_place_name, normalise_place_name
from app.backend.utils.columns import select_columns
from app.backend.utils.db_errors import is_unique_violation

BATCH_SIZE = 2000
LEASE_SECONDS = 120
MIN_ARCHIVE_LIMIT = 50
ARCHIVE_SHARE = 0.01
ORDER_NUMBER_LENGTH = 32
FILE_NAME_LENGTH = 255
COUNT_KEYS = ("added", "renamed", "moved", "recategorised", "archived", "restored")
OBLAST_LEVEL_CATEGORIES = (PlaceCategory.OBLAST.value, PlaceCategory.SPECIAL_CITY.value)
SessionMaker = async_sessionmaker[AsyncSession]


class EditionBusyError(Exception):
    """Another import holds the edition (or is loading another one), or this run lost its lease"""


class ImportRefusedError(Exception):
    """The edition is not loaded, nothing is written: the message says why and what to do (the CLI exits 2)"""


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
    refusal: Optional[str] = None      # a dry run reports the refusal a real run would answer with

    def stored(self) -> Dict[str, int]:
        """What place_editions.counts holds"""
        return {"added": self.added, "renamed": self.renamed, "moved": self.moved,
                "recategorised": self.recategorised, "archived": self.archived, "restored": self.restored}


@dataclass
class _Known:
    """One row of places as the load sees it (shared by id and by code; changed in place as the load goes)"""
    id: int
    code: Optional[str]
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

    def counts(self) -> Dict[str, int]:
        return {key: getattr(self, key) for key in COUNT_KEYS}


@dataclass(frozen=True)
class _Claim:
    edition_id: int
    token: str
    order_number: str
    edition_date: date
    base: Dict[str, int]              # the counts the edition already held when this run claimed it (a resume)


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


def _clock() -> datetime:
    """UTC without a zone: what the DateTime columns of the lease hold"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _load_known(session_maker: SessionMaker) -> tuple[Dict[int, _Known], Dict[str, _Known]]:
    by_id: Dict[int, _Known] = {}
    by_code: Dict[str, _Known] = {}
    async with session_maker() as session:
        found = await session.exec(select_columns(
            Place.id, Place.code, Place.level, Place.category, Place.name, Place.parent_id, Place.oblast_id,
            Place.raion_id, Place.hromada_id, Place.settlement_id, Place.is_deleted, Place.edition_id, Place.source))
        for (place_id, code, level, category, name, parent_id, oblast_id, raion_id, hromada_id, settlement_id,
             is_deleted, edition_id, source) in found.all():
            known = _Known(id=place_id, code=code, level=level, category=category, name=name, parent_id=parent_id,
                           ancestors=(oblast_id, raion_id, hromada_id, settlement_id), is_deleted=bool(is_deleted),
                           edition_id=edition_id, source=source)
            by_id[place_id] = known
            if code is not None:
                by_code[code] = known
        await session.commit()
    return by_id, by_code


def refusal_of(by_code: Dict[str, _Known], rows: Sequence[CodifierRow], edition_date: date,
               latest_date: Optional[date], allow_archive: Optional[int], allow_older: bool) -> Optional[str]:
    """Why this edition must not be loaded as it stands, or None. The numbers are those of a dry run."""
    present = {row.code for row in rows}
    live = [known for known in by_code.values() if not known.is_deleted]
    vanished = [known for known in live if known.code not in present]
    limit = max(MIN_ARCHIVE_LIMIT, int(len(live) * ARCHIVE_SHARE))
    accepted = allow_archive is not None and allow_archive >= len(vanished)
    if not accepted:
        if len(vanished) > limit:
            return (f"the edition would archive {len(vanished)} places (the limit is {limit}): a truncated file? "
                    f"Check it with --dry-run; if it is right, repeat with --allow-archive {len(vanished)}")
        if any(known.category in OBLAST_LEVEL_CATEGORIES for known in vanished):
            return (f"the edition would archive an oblast-level place ({len(vanished)} places in all): a truncated "
                    f"file? If it is right, repeat with --allow-archive {len(vanished)}")
    if latest_date is not None and edition_date < latest_date and not allow_older:
        return (f"the edition is dated {edition_date.isoformat()}, before the latest loaded one "
                f"({latest_date.isoformat()}): the wrong file? If it is right, repeat with --allow-older")
    return None


async def _latest_finished_date(session_maker: SessionMaker) -> Optional[date]:
    async with session_maker() as session:
        found = (await session.exec(select(func.max(PlaceEdition.edition_date))
                                    .where(col(PlaceEdition.loaded_at).is_not(None)))).one()
        await session.commit()
    return found


async def _edition_of(session_maker: SessionMaker, file_sha256: str) -> Optional[PlaceEdition]:
    async with session_maker() as session:
        found = (await session.exec(select(PlaceEdition).where(col(PlaceEdition.file_sha256) == file_sha256))).first()
        await session.commit()
    return found


def _pending() -> Any:
    return col(PlaceEdition.loaded_at).is_(None), col(PlaceEdition.abandoned_at).is_(None)


async def _take(session_maker: SessionMaker, edition_id: int, token: str) -> bool:
    """The conditional UPDATE of the lease: true when this run holds the edition (nobody does, or the lease ended)"""
    now = _clock()
    async with session_maker() as session:
        result = await session.exec(
            update(PlaceEdition)
            .where(col(PlaceEdition.id) == edition_id, *_pending(),
                   (col(PlaceEdition.claimed_until).is_(None)) | (col(PlaceEdition.claimed_until) < now))
            .values(claim_token=token, claimed_until=now + timedelta(seconds=LEASE_SECONDS))
            .execution_options(synchronize_session=False))
        await session.commit()
    return result.rowcount == 1


async def _claim(session_maker: SessionMaker, order_number: str, edition_date: date, file_name: str,
                 file_sha256: str) -> Optional[_Claim]:
    """The claim of the edition of this file; None when it was loaded completely before"""
    token = secrets.token_hex(16)
    existing = await _edition_of(session_maker, file_sha256)
    if existing is not None:
        if existing.loaded_at is not None:
            return None
        if existing.order_number != order_number or existing.edition_date != edition_date:
            raise ImportRefusedError(
                f"edition {existing.id} of this file is pending with order {existing.order_number} and date "
                f"{existing.edition_date.isoformat()}: run it again with the same --order and --date")
        if not await _take(session_maker, existing.id, token):
            raise EditionBusyError(f"edition {existing.id} is being loaded by another run")
        return _Claim(existing.id, token, existing.order_number, existing.edition_date,
                      {key: int(existing.counts.get(key, 0)) for key in COUNT_KEYS})
    now = _clock()
    async with session_maker() as session:
        others = (await session.exec(select(PlaceEdition.id, PlaceEdition.file_name, PlaceEdition.claimed_until)
                                     .where(*_pending()))).all()
        await session.commit()
    for other_id, other_file, claimed_until in others:
        if claimed_until is not None and claimed_until >= now:
            raise EditionBusyError(f"edition {other_id} ({other_file}) is being loaded by another run")
        raise ImportRefusedError(
            f"edition {other_id} ({other_file}) was started and not finished: load that file again to finish it, "
            f"or give it up with --abandon {other_id}")
    try:
        async with session_maker() as session:
            edition = PlaceEdition(order_number=order_number, edition_date=edition_date, file_name=file_name,
                                   file_sha256=file_sha256, claim_token=token,
                                   claimed_until=now + timedelta(seconds=LEASE_SECONDS),
                                   counts={key: 0 for key in COUNT_KEYS})
            session.add(edition)
            await session.flush()
            edition_id = edition.id
            await session.commit()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise EditionBusyError("this file is being loaded by another run") from exc
    # two different files started at the same moment both passed the check above: the one that sees the other's
    # lease gives up (both may; nothing was written beyond the bookkeeping row)
    async with session_maker() as session:
        rival = (await session.exec(select(PlaceEdition.id).where(*_pending(), col(PlaceEdition.id) != edition_id))).first()
        await session.commit()
    if rival is not None:
        await _release(session_maker, edition_id, token)
        await abandon_edition(session_maker, edition_id)
        raise EditionBusyError(f"edition {rival} is being loaded by another run")
    return _Claim(edition_id, token, order_number, edition_date, {key: 0 for key in COUNT_KEYS})


async def _release(session_maker: SessionMaker, edition_id: int, token: str) -> None:
    """Give the lease back (a failure inside the process): the same file can be run again at once"""
    async with session_maker() as session:
        await session.exec(update(PlaceEdition)
                           .where(col(PlaceEdition.id) == edition_id, col(PlaceEdition.claim_token) == token)
                           .values(claimed_until=None).execution_options(synchronize_session=False))
        await session.commit()


async def abandon_edition(session_maker: SessionMaker, edition_id: int) -> bool:
    """Give up a pending edition nobody is running (cli places import --abandon): the places it wrote stay, the next
    edition corrects them; its file hash is replaced so the same file can be loaded again. False: not pending, or a
    run holds its lease."""
    now = _clock()
    async with session_maker() as session:
        result = await session.exec(
            update(PlaceEdition)
            .where(col(PlaceEdition.id) == edition_id, *_pending(),
                   (col(PlaceEdition.claimed_until).is_(None)) | (col(PlaceEdition.claimed_until) < now))
            .values(abandoned_at=now, file_sha256=f"abandoned-{edition_id}", claim_token=None, claimed_until=None)
            .execution_options(synchronize_session=False))
        await session.commit()
    return result.rowcount == 1


async def _record_progress(session: AsyncSession, claim: _Claim, tally: _Tally) -> None:
    """The last statement of a batch transaction: renew the lease and store the counts so far (the counts the edition
    held at the claim plus this run's), by id and token; a run that lost its lease rolls its batch back"""
    counts = {key: claim.base[key] + value for key, value in tally.counts().items()}
    result = await session.exec(
        update(PlaceEdition)
        .where(col(PlaceEdition.id) == claim.edition_id, col(PlaceEdition.claim_token) == claim.token)
        .values(claimed_until=_clock() + timedelta(seconds=LEASE_SECONDS), counts=counts)
        .execution_options(synchronize_session=False))
    if result.rowcount != 1:
        raise EditionBusyError("this run lost the lease of its edition")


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
    def __init__(self, by_id: Dict[int, _Known], by_code: Dict[str, _Known], edition_id: int) -> None:
        self.by_id, self.by_code, self.edition_id = by_id, by_code, edition_id
        self.tally = _Tally()
        self.fake_ids = 0

    def parent_of(self, row: CodifierRow) -> Optional[_Known]:
        return self.by_code[row.parent_code] if row.parent_code is not None else None

    async def apply(self, session: Optional[AsyncSession], batch: Sequence[CodifierRow]) -> None:
        """Classify the rows of a batch and write them (session None: a dry run, nothing is written)"""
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
                known = _Known(id=place_id, code=row.code, level=row.level.value, category=row.category.value,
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


async def _finish(session_maker: SessionMaker, claim: _Claim, counts: EditionCounts) -> None:
    """The edition is finished: the conditional UPDATE by id and token is the first statement, then the audit row and
    the event, one transaction. The order and the date are those of the edition row."""
    async with session_maker() as session:
        result = await session.exec(
            update(PlaceEdition)
            .where(col(PlaceEdition.id) == claim.edition_id, col(PlaceEdition.claim_token) == claim.token)
            .values(loaded_at=_clock(), claim_token=None, claimed_until=None, counts=counts.stored())
            .execution_options(synchronize_session=False))
        if result.rowcount != 1:
            raise EditionBusyError("this run lost the lease of its edition")
        await create_audit_log(
            session, AuditEvent.PLACE_IMPORT,
            params={"order_number": claim.order_number, "edition_date": claim.edition_date.isoformat(),
                    **counts.stored()})
        await session.flush()
        publish_dictionary_changed(session, Dictionary.PLACES)
        await session.commit()


async def import_edition(session_maker: SessionMaker, rows: Sequence[CodifierRow], *, order_number: str,
                         edition_date: date, file_name: str, file_sha256: str, dry_run: bool,
                         allow_archive: Optional[int] = None, allow_older: bool = False) -> EditionCounts:
    """Load the rows of one edition (see the module). dry_run reads the same way, writes nothing and reports the
    refusal a real run would answer with. The rows are checked first (CodifierFormatError): a parent is a row of the
    edition and comes before its children. ImportRefusedError / EditionBusyError: nothing of this run was written."""
    check_codifier_rows(list(rows))
    if len(order_number) > ORDER_NUMBER_LENGTH or len(file_name) > FILE_NAME_LENGTH:
        raise ImportRefusedError(f"the order number is at most {ORDER_NUMBER_LENGTH} characters, "
                                 f"the file name {FILE_NAME_LENGTH}")
    loaded = await _edition_of(session_maker, file_sha256)
    if loaded is not None and loaded.loaded_at is not None:
        return EditionCounts(already_loaded=True, dry_run=dry_run)

    by_id, by_code = await _load_known(session_maker)
    latest = await _latest_finished_date(session_maker)
    refusal = refusal_of(by_code, rows, edition_date, latest, allow_archive, allow_older)
    if dry_run:
        loader = _Loader(by_id, by_code, loaded.id if loaded is not None else 0)
        for start in range(0, len(rows), BATCH_SIZE):
            await loader.apply(None, rows[start:start + BATCH_SIZE])
        present = {row.code for row in rows}
        loader.tally.archived = sum(1 for known in by_code.values() if known.code not in present and not known.is_deleted)
        return replace(_counts_of(loader.tally), dry_run=True, refusal=refusal)
    if refusal is not None:
        raise ImportRefusedError(refusal)

    claim = await _claim(session_maker, order_number, edition_date, file_name, file_sha256)
    if claim is None:
        return EditionCounts(already_loaded=True)
    try:
        # the claim may have waited for another run: read the places again, and check again what was checked
        by_id, by_code = await _load_known(session_maker)
        refusal = refusal_of(by_code, rows, edition_date, await _latest_finished_date(session_maker), allow_archive,
                             allow_older)
        if refusal is not None:
            raise ImportRefusedError(refusal)
        counts = await _load(session_maker, claim, rows, by_id, by_code)
        await _finish(session_maker, claim, counts)
    except BaseException:
        await _release(session_maker, claim.edition_id, claim.token)
        raise
    return counts


def _counts_of(tally: _Tally, totals: Optional[Dict[str, int]] = None) -> EditionCounts:
    """The counts of a run; totals: the counts the edition holds when this run resumed one (they include this run's)"""
    counts = totals if totals is not None else tally.counts()
    return EditionCounts(added=counts["added"], renamed=counts["renamed"], moved=counts["moved"],
                         recategorised=counts["recategorised"], archived=counts["archived"],
                         restored=counts["restored"], unchanged=tally.unchanged)


async def _load(session_maker: SessionMaker, claim: _Claim, rows: Sequence[CodifierRow], by_id: Dict[int, _Known],
                by_code: Dict[str, _Known]) -> EditionCounts:
    loader = _Loader(by_id, by_code, claim.edition_id)
    for start in range(0, len(rows), BATCH_SIZE):
        async with session_maker() as session:
            await loader.apply(session, rows[start:start + BATCH_SIZE])
            await _record_progress(session, claim, loader.tally)
            await session.commit()

    present = {row.code for row in rows}
    vanished = sorted(known.id for known in by_code.values() if known.code not in present and not known.is_deleted)
    for start in range(0, len(vanished), BATCH_SIZE):
        chunk = vanished[start:start + BATCH_SIZE]
        loader.tally.archived += len(chunk)
        async with session_maker() as session:
            await session.exec(update(Place).where(col(Place.id).in_(chunk)).values(is_deleted=True, updated_at=_now()))
            await _record_progress(session, claim, loader.tally)
            await session.commit()
    await _follow_stored_parents(session_maker, present)
    totals = {key: claim.base[key] + value for key, value in loader.tally.counts().items()}
    return _counts_of(loader.tally, totals)


async def _follow_stored_parents(session_maker: SessionMaker, present: set[str]) -> None:
    """The rows no edition row feeds keep their parent and take its ancestors: places added by hand, and codifier
    places that are not in this edition (archived). The rows are read again here, and each UPDATE names the parent the
    row was read with, so a place the API moved meanwhile is left as it is."""
    by_id, _ = await _load_known(session_maker)
    changes: List[tuple[_Known, tuple[Optional[int], Optional[int], Optional[int], Optional[int]]]] = []
    for known in sorted(by_id.values(), key=lambda item: item.id):
        if known.code is not None and known.code in present:
            continue
        parent = by_id.get(known.parent_id) if known.parent_id is not None else None
        ancestors = _ancestors(parent)
        if ancestors != known.ancestors:
            known.ancestors = ancestors              # a child later in the list reads the parent's new ancestors
            changes.append((known, ancestors))
    for start in range(0, len(changes), BATCH_SIZE):
        async with session_maker() as session:
            for known, ancestors in changes[start:start + BATCH_SIZE]:
                parent_is = col(Place.parent_id).is_(None) if known.parent_id is None else \
                    col(Place.parent_id) == known.parent_id
                await session.exec(update(Place).where(col(Place.id) == known.id, parent_is)
                                   .values(oblast_id=ancestors[0], raion_id=ancestors[1], hromada_id=ancestors[2],
                                           settlement_id=ancestors[3], updated_at=_now())
                                   .execution_options(synchronize_session=False))
            await session.commit()
