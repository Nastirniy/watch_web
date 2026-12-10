"""The purge of the audit log: the only delete of audit rows (the restore carry-over aside, which repeats it).

Run only by the audit-purge tool service (cli/audit.py; docker-compose.audit.yml, a user of its own), by hand or by
the daily retention timer; no route removes a row. By category and age only: the rows of one category older than a
number of days, never below audit.min_purge_age_days, never an audit.purge row (the record of a removal stays).

One purge, in this order:
1. the rows are read in id order (batches by the primary key, each read its own transaction) and written to an
   archive folder (services/audit/archive.py), at most audit.purge_max_rows of them; the folder gets its name only
   when the file and its manifest are complete and flushed;
2. the rows of the file are removed by id in batches of audit.purge_batch_size, each DELETE the first statement of
   its own transaction (a DELETE after a plain read answers 1020 under MariaDB's snapshot isolation while the API
   writes; the rule of services/events/cleanup.py);
3. the audit.purge row (category, cutoff, the archive and its sha256; the id range and the count of the rows
   REMOVED) is written in the transaction of the FIRST batch, for that batch, and every later batch moves its
   max_id and row_count on in its own transaction, after its DELETE: no row is ever removed without the record, the
   archive was complete before it, and the record never names a row that is still stored.

A run killed between batches leaves a purge row that says what was removed (fewer rows than its archive holds; the
rest of the file is still stored, and a restore that applies the purge again removes no more than the record says);
the next run archives what is left again (a second file, a second row). One purge at a time: purge_lock (GET_LOCK on MariaDB, on a
connection of its own; a flag of the process elsewhere). No FastAPI.
"""
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

from sqlalchemy import ColumnElement, and_, delete, func, or_, text, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.config import AuditConfig
from app.backend.enums.audit import AuditCategory, AuditEvent
from app.backend.enums.errors import ErrorCode
from app.backend.errors.coded import CodedError
from app.backend.models.audit import AuditLog
from app.backend.services.audit.archive import ArchiveWriter
from app.backend.services.audit.settings import read_audit_settings
from app.backend.services.audit.writer import create_audit_log, stored_params
from app.backend.utils.columns import select_columns, table_of

TABLE = table_of(AuditLog)
T = TABLE.c
PURGE_LOCK_NAME = "watch_web_audit_purge"
READ_BATCH = 1000
VIA_CLI = "cli"
VIA_RETENTION = "retention"
REFUSED_ARCHIVE_NOT_CONFIGURED = "archive_not_configured"
REFUSED_RUNNING = "running"


class PurgeRefused(Exception):
    """The tool refuses to purge: code is archive_not_configured or running (no problem type: no route purges)"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PurgeResult:
    """What one purge removed (dry_run: would remove). remaining: rows it left for a next round (purge_max_rows)"""
    category: AuditCategory
    older_than_days: int
    cutoff: datetime
    dry_run: bool
    count: int = 0
    remaining: int = 0
    min_id: Optional[int] = None
    max_id: Optional[int] = None
    archive_name: Optional[str] = None
    archive_sha256: Optional[str] = None


@dataclass(frozen=True)
class RetentionOutcome:
    """The retention run of one category: every round of it; refused: the code of the refusal (nothing removed)"""
    category: AuditCategory
    retention_days: int
    count: int = 0
    archive_names: Sequence[str] = ()
    refused: Optional[str] = None


_held = False       # the lock of a database without GET_LOCK (sqlite in tests): one purge per process


@asynccontextmanager
async def purge_lock(engine: AsyncEngine) -> AsyncIterator[None]:
    """One purge at a time, across processes on MariaDB / MySQL: GET_LOCK without waiting, on a connection kept open
    until the end (the server frees the lock when the holder's connection closes). Taken already: PurgeRefused"""
    global _held
    if engine.dialect.name != "mysql":
        if _held:
            raise PurgeRefused(REFUSED_RUNNING)
        _held = True
        try:
            yield
        finally:
            _held = False
        return
    async with engine.connect() as connection:
        acquired = (await connection.execute(
            text("SELECT GET_LOCK(:name, 0)"), {"name": PURGE_LOCK_NAME})).scalar()
        if acquired != 1:
            raise PurgeRefused(REFUSED_RUNNING)
        try:
            yield
        finally:
            await connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": PURGE_LOCK_NAME})


def _naive_utc(moment: datetime) -> datetime:
    """created_at is stored as UTC without a zone"""
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo is not None else moment


def purged_rows(category: AuditCategory, cutoff: datetime) -> ColumnElement[bool]:
    """The rows a purge of the category takes: older than cutoff, never the record of a purge (rows without an event
    belong to no category and are never taken)"""
    return and_(T.category == category.value, T.created_at < _naive_utc(cutoff),
                or_(T.event.is_(None), T.event != AuditEvent.AUDIT_PURGE.code))


def check_age(category: AuditCategory, older_than_days: int, min_purge_age_days: int) -> None:
    """A purge of rows younger than the minimum age is refused (audit_purge_too_recent), whatever the category"""
    if older_than_days < min_purge_age_days:
        raise CodedError(ErrorCode.AUDIT_PURGE_TOO_RECENT, category_name=category.value, min_days=min_purge_age_days)


def _revision(connection: Connection) -> Optional[str]:
    if not sa_inspect(connection).has_table("alembic_version"):
        return None
    value = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
    return None if value is None else str(value)


async def _schema_revision(session: AsyncSession) -> Optional[str]:
    """The migration revision of the database, for the manifest (None: a database made without migrations)"""
    revision = await (await session.connection()).run_sync(_revision)
    await session.commit()
    return revision


async def _count(session: AsyncSession, condition: ColumnElement[bool]) -> int:
    count = (await session.exec(select(func.count()).select_from(TABLE).where(condition))).one()
    await session.commit()
    return int(count)


async def _read_batch(session: AsyncSession, condition: ColumnElement[bool], after_id: int,
                      limit: int) -> List[Dict[str, Any]]:
    """The next rows in id order, every column as stored; the read is its own transaction"""
    rows = (await session.exec(
        select_columns(*T).where(condition, T.id > after_id).order_by(T.id).limit(limit))).all()
    await session.commit()
    return [dict(row._mapping) for row in rows]


async def _delete_batch(session: AsyncSession, ids: Sequence[int], record: Dict[str, Any],
                        purge_row_id: Optional[int]) -> int:
    """Remove the rows of ids (in id order): the DELETE is the first statement of the transaction. In the same
    transaction the audit.purge row is written (the first batch: purge_row_id None) or moved on to this batch
    (record: its params, row_count and max_id up to this batch). The id of the purge row"""
    await session.exec(delete(TABLE).where(T.id.in_(ids)))
    if purge_row_id is None:
        row = await create_audit_log(session, AuditEvent.AUDIT_PURGE, params=record)
        if row is None:
            raise RuntimeError("unreachable: audit.purge is of the category audit, which is never off")
        await session.commit()
        return row.id
    await session.exec(update(TABLE).where(T.id == purge_row_id).values(
        params=stored_params(AuditEvent.AUDIT_PURGE, record)))
    await session.commit()
    return purge_row_id


async def _purge(session: AsyncSession, config: AuditConfig, category: AuditCategory, older_than_days: int,
                 cutoff: datetime, via: str, now: datetime) -> PurgeResult:
    """One purge under the lock: archive, then delete with the record"""
    condition = purged_rows(category, cutoff)
    revision = await _schema_revision(session)
    ids: List[int] = []
    with ArchiveWriter(config.archive_dir, category.value, now) as archive:
        while len(ids) < config.purge_max_rows:
            rows = await _read_batch(session, condition, ids[-1] if ids else 0,
                                     min(READ_BATCH, config.purge_max_rows - len(ids)))
            for row in rows:
                archive.add(row)
                ids.append(int(row["id"]))
            if len(rows) < READ_BATCH:
                break
        if not ids:
            return PurgeResult(category, older_than_days, cutoff, dry_run=False)
        manifest = archive.finish(cutoff=cutoff, schema_revision=revision)
    remaining = await _count(session, and_(condition, T.id > ids[-1]))
    purge_row_id: Optional[int] = None
    for start in range(0, len(ids), config.purge_batch_size):
        batch = ids[start:start + config.purge_batch_size]
        # what is removed once this batch commits: the record is true after a kill at any point
        record = {
            "category_name": category.value, "older_than_days": older_than_days, "cutoff": manifest.cutoff,
            "row_count": start + len(batch), "min_id": manifest.min_id, "max_id": batch[-1],
            "archive_name": manifest.name, "archive_sha256": manifest.sha256, "via": via}
        purge_row_id = await _delete_batch(session, batch, record, purge_row_id)
    return PurgeResult(category, older_than_days, cutoff, dry_run=False, count=len(ids), remaining=remaining,
                       min_id=manifest.min_id, max_id=manifest.max_id, archive_name=manifest.name,
                       archive_sha256=manifest.sha256)


async def _dry_run(session: AsyncSession, config: AuditConfig, category: AuditCategory, older_than_days: int,
                   cutoff: datetime) -> PurgeResult:
    total = await _count(session, purged_rows(category, cutoff))
    count = min(total, config.purge_max_rows)
    return PurgeResult(category, older_than_days, cutoff, dry_run=True, count=count, remaining=total - count)


def _require_archive(config: AuditConfig) -> None:
    if not config.archive_dir:
        raise PurgeRefused(REFUSED_ARCHIVE_NOT_CONFIGURED)


async def purge(engine: AsyncEngine, config: AuditConfig, category: AuditCategory, older_than_days: int, *,
                dry_run: bool = False, now: Optional[datetime] = None, via: str = VIA_CLI) -> PurgeResult:
    """Remove the rows of category older than older_than_days (at most audit.purge_max_rows; remaining says what is
    left). dry_run counts and changes nothing. Refused: CodedError audit_purge_too_recent, PurgeRefused"""
    now = now or datetime.now(timezone.utc)
    check_age(category, older_than_days, config.min_purge_age_days)
    cutoff = now - timedelta(days=older_than_days)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        if dry_run:
            return await _dry_run(session, config, category, older_than_days, cutoff)
        _require_archive(config)
        async with purge_lock(engine):
            return await _purge(session, config, category, older_than_days, cutoff, via, now)


async def run_retention(engine: AsyncEngine, config: AuditConfig, *, dry_run: bool = False,
                        now: Optional[datetime] = None) -> List[RetentionOutcome]:
    """The daily run: every category with a retention_days (audit_settings) loses its rows older than that, round
    after round until none is left. A stored retention below the minimum age (the minimum was raised since) is
    refused for that category and the others run. Categories without a retention are left out of the answer"""
    now = now or datetime.now(timezone.utc)
    if not dry_run:
        _require_archive(config)
    outcomes: List[RetentionOutcome] = []
    async with AsyncSession(engine, expire_on_commit=False) as session:
        settings = await read_audit_settings(session)
        await session.commit()
        retained = [(category, days) for category in AuditCategory
                    if (days := settings.retention_days(category)) is not None]
        if dry_run:
            for category, days in retained:
                outcomes.append(await _retain(session, config, category, days, now, dry_run=True))
            return outcomes
        async with purge_lock(engine):
            for category, days in retained:
                outcomes.append(await _retain(session, config, category, days, now, dry_run=False))
    return outcomes


async def _retain(session: AsyncSession, config: AuditConfig, category: AuditCategory, days: int, now: datetime, *,
                  dry_run: bool) -> RetentionOutcome:
    try:
        check_age(category, days, config.min_purge_age_days)
    except CodedError as exc:
        return RetentionOutcome(category, days, refused=exc.code.value)
    cutoff = now - timedelta(days=days)
    if dry_run:
        counted = await _dry_run(session, config, category, days, cutoff)
        return RetentionOutcome(category, days, count=counted.count + counted.remaining)
    count, names = 0, []
    while True:
        result = await _purge(session, config, category, days, cutoff, VIA_RETENTION, now)
        count += result.count
        if result.archive_name is not None:
            names.append(result.archive_name)
        if result.remaining == 0 or result.count == 0:
            return RetentionOutcome(category, days, count=count, archive_names=tuple(names))
