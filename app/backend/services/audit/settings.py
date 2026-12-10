"""The settings of the audit log: the switch and the retention of every category (table audit_settings).

A category that is off writes no row (create_audit_log returns None), except the events of ALWAYS_WRITTEN; the
category audit is never off. Publishing an event (services/events) never depends on a switch.

Writers read the settings through load_audit_settings: cached per process for SETTINGS_CACHE_TTL_SECONDS, so another
api worker, the media worker and a CLI keep the old value for up to that long after a change (the process that changed
them stores the new value at once: store_audit_settings). The read never runs on the caller's session (a plain read
inside a write that has not locked its rows yet would take the snapshot of the transaction: MariaDB 1020,
utils/row_locks.py) and never takes a connection of the request pool (a writer holding one and waiting for a second
exhausts the pool when many do it at once): it has an engine of its own, one connection per process
(database.get_audit_settings_engine). One read runs at a time, in a task of its own: with a value at hand the others
keep it, without one (the first write of a process that was not primed) they wait for that one read. A read that fails keeps the last
value (every category on when there is none) for SETTINGS_RETRY_SECONDS and is logged once, and a read is given up
after SETTINGS_READ_TIMEOUT_SECONDS: reading the settings never fails a write and never holds one for long.

The routes read and change the rows themselves (read_audit_settings, change_audit_settings). No FastAPI.
"""
import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Mapping, Optional, Sequence

from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.database import get_audit_settings_engine
from app.backend.enums.audit import SWITCHABLE, AuditCategory, AuditEvent, is_switchable
from app.backend.enums.errors import ErrorCode
from app.backend.errors.coded import CodedError
from app.backend.models.audit_settings import AuditSetting
from app.backend.utils.logging_config import get_logger
from app.backend.utils.row_locks import lock_all, start_write

_logger = get_logger("audit")
SETTINGS_CACHE_TTL_SECONDS = 15.0
SETTINGS_RETRY_SECONDS = 5.0
# How long one read may take, connection included. The driver has no read timeout of its own: a read waiting behind
# a metadata lock (DDL on audit_settings) or on a network that answers nothing would never return, and a process
# without a value would keep every switchable audit write waiting, its locks held
SETTINGS_READ_TIMEOUT_SECONDS = 5.0
_CATEGORIES = {category.value: category for category in AuditCategory}


@dataclass(frozen=True)
class CategorySetting:
    """The settings of one category; a category without a row is on and keeps its rows"""
    category: AuditCategory
    enabled: bool = True
    retention_days: Optional[int] = None
    updated_at: Optional[datetime] = None
    updated_by: Optional[int] = None


@dataclass(frozen=True)
class AuditSettings:
    """The settings of every category, in the order of the catalog"""
    categories: Mapping[AuditCategory, CategorySetting]

    def of(self, category: AuditCategory) -> CategorySetting:
        return self.categories.get(category) or CategorySetting(category)

    def enabled(self, category: AuditCategory) -> bool:
        return category not in SWITCHABLE or self.of(category).enabled

    def retention_days(self, category: AuditCategory) -> Optional[int]:
        return self.of(category).retention_days

    def writes(self, event: AuditEvent) -> bool:
        """The event is written: it cannot be switched off, or its category is on"""
        return not is_switchable(event) or self.enabled(event.category)


@dataclass(frozen=True)
class CategoryChange:
    """What a request changes of one category: a member left as None stays (keep_retention: retention_days was not
    in the request; retention_days None with keep_retention False clears it)"""
    category: AuditCategory
    enabled: Optional[bool] = None
    retention_days: Optional[int] = None
    keep_retention: bool = True


@dataclass(frozen=True)
class SettingsChange:
    """What change_audit_settings changed: the categories with their values before and after (empty: nothing)"""
    before: Dict[str, Dict[str, object]]
    after: Dict[str, Dict[str, object]]
    settings: AuditSettings

    @property
    def category_names(self) -> List[str]:
        return list(self.after)


def _settings(rows: Sequence[AuditSetting]) -> AuditSettings:
    """The stored rows as settings; a category this code does not know (a newer release's) is left out"""
    stored = {_CATEGORIES[row.category]: row for row in rows if row.category in _CATEGORIES}
    return AuditSettings({
        category: CategorySetting(category, enabled=stored[category].enabled or category not in SWITCHABLE,
                                  retention_days=stored[category].retention_days,
                                  updated_at=stored[category].updated_at, updated_by=stored[category].updated_by)
        if category in stored else CategorySetting(category)
        for category in AuditCategory})


async def read_audit_settings(session: AsyncSession) -> AuditSettings:
    """The settings as stored now: one plain read on the session given"""
    return _settings((await session.exec(select(AuditSetting))).all())


async def fetch_audit_settings(session: Optional[AsyncSession]) -> AuditSettings:
    """The stored settings, read on the settings engine of this process; session, the caller's, is not touched"""
    async with AsyncSession(get_audit_settings_engine(), expire_on_commit=False) as own:
        return await read_audit_settings(own)


# What is taken as a failed read: no connection in time (the pool of one, the server), a lost or refused connection, a
# statement the server gave up on, a read longer than SETTINGS_READ_TIMEOUT_SECONDS (asyncio.TimeoutError). The driver reports more than that under the same classes (pymysql answers
# OperationalError for an unknown column too, 1054): those fail open as well, every category written, logged once.
# Anything else reaches the caller.
READ_FAILURES = (OperationalError, InterfaceError, PoolTimeout, OSError, asyncio.TimeoutError)
_DEFAULTS = AuditSettings({})       # every category on, nothing removed

_value: Optional[AuditSettings] = None
_expires = 0.0
# Bumped by every store: a read that began before one must not replace it (it may predate the change)
_generation = 0
# The read in flight of this process, if any, a task of its own: no caller owns it, so a caller that is cancelled
# (a client that went away, a stopped job of the worker) never ends the read the others wait for
_read: Optional["asyncio.Task[AuditSettings]"] = None
_failing = False


def invalidate_audit_settings_cache() -> None:
    """The next writer reads the settings again; until that read returns the others keep the value they have"""
    global _expires, _generation
    _generation += 1
    _expires = 0.0


def store_audit_settings(stored: AuditSettings) -> None:
    """The settings this process has just committed: its writers go by them at once"""
    global _value, _expires, _generation
    _generation += 1
    _value, _expires = stored, time.monotonic() + SETTINGS_CACHE_TTL_SECONDS


def reset_audit_settings_cache() -> None:
    """Forget everything, a read in flight included (tests: the cache is per process, a test is not)"""
    global _value, _expires, _generation, _read, _failing
    _generation += 1
    _value, _expires, _read, _failing = None, 0.0, None, False


async def _refresh(session: Optional[AsyncSession]) -> AuditSettings:
    """Read the settings and store them. A failed read keeps the last value for SETTINGS_RETRY_SECONDS; without one
    the defaults (every category on) are the value for that long, so the writers of a process that has never read
    them do not each wait for a database that does not answer"""
    global _value, _expires, _failing
    generation = _generation
    try:
        loaded = await asyncio.wait_for(fetch_audit_settings(session), timeout=SETTINGS_READ_TIMEOUT_SECONDS)
    except READ_FAILURES as exc:
        if not _failing:
            _failing = True
            _logger.error(f"Audit settings: the read failed ({type(exc).__name__}); the last value stays in use "
                          f"(every category written when there is none) and the read is retried every "
                          f"{SETTINGS_RETRY_SECONDS:.0f} s")
        if generation == _generation:
            if _value is None:
                _value = _DEFAULTS
            _expires = time.monotonic() + SETTINGS_RETRY_SECONDS
        return _DEFAULTS if _value is None else _value
    if _failing:
        _failing = False
        _logger.info("Audit settings: read again")
    if generation != _generation:
        return loaded if _value is None else _value       # stored or invalidated meanwhile: that one wins
    _value, _expires = loaded, time.monotonic() + SETTINGS_CACHE_TTL_SECONDS
    return loaded


def _read_finished(task: "asyncio.Task[AuditSettings]") -> None:
    global _read
    if _read is task:
        _read = None
    if not task.cancelled():
        task.exception()        # retrieved here: a read nobody waits for any more is no unretrieved exception


async def load_audit_settings(session: Optional[AsyncSession]) -> AuditSettings:
    """The settings a writer goes by: cached for SETTINGS_CACHE_TTL_SECONDS, read again by one read at a time. The
    caller that finds them expired starts the read and waits for it; meanwhile the others keep the value at hand,
    or wait for that read when there is none. A caller cancelled while it waits leaves the read running."""
    global _read
    if _value is not None and time.monotonic() < _expires:
        return _value
    read = _read
    if read is None:
        read = _read = asyncio.ensure_future(_refresh(session))
        read.add_done_callback(_read_finished)
    elif _value is not None:
        return _value
    return await asyncio.shield(read)


async def prime_audit_settings() -> None:
    """Read the settings before the first write of this process (the api start). A read that fails as READ_FAILURES
    (the database does not answer) is logged and the start goes on with every category written; any other error
    stops the start, as a bug anywhere in it does."""
    await load_audit_settings(None)


async def event_is_written(session: AsyncSession, event: AuditEvent) -> bool:
    """create_audit_log would write the event now (the settings are read only for an event that can be off)"""
    return not is_switchable(event) or (await load_audit_settings(session)).enabled(event.category)


def _stored(setting: CategorySetting) -> Dict[str, object]:
    return {"enabled": setting.enabled, "retention_days": setting.retention_days}


def check_changes(changes: Sequence[CategoryChange], min_purge_age_days: int) -> None:
    """What needs no row: a category that cannot be switched off (422 audit_category_not_switchable), a retention
    below the minimum age of a purge (422 audit_purge_too_recent)"""
    for change in changes:
        if change.enabled is False and change.category not in SWITCHABLE:
            raise CodedError(ErrorCode.AUDIT_CATEGORY_NOT_SWITCHABLE, category_name=change.category.value)
        if change.retention_days is not None and change.retention_days < min_purge_age_days:
            raise CodedError(ErrorCode.AUDIT_PURGE_TOO_RECENT, category_name=change.category.value,
                             min_days=min_purge_age_days)


async def change_audit_settings(session: AsyncSession, changes: Sequence[CategoryChange], *, actor_id: Optional[int],
                                min_purge_age_days: int) -> SettingsChange:
    """Apply the changes (the caller writes the audit row, commits and invalidates the cache).

    The write begins with the lock of every row of the table, in category order: two changes at once run one after
    the other. A category without a row gets one (seeding inserts the rows; only a database that was never seeded
    lacks them)."""
    check_changes(changes, min_purge_age_days)
    await start_write(session)
    rows = {row.category: row for row in await lock_all(
        session, select(AuditSetting).order_by(col(AuditSetting.category)))}
    current = _settings(list(rows.values()))
    before: Dict[str, Dict[str, object]] = {}
    after: Dict[str, Dict[str, object]] = {}
    now = datetime.now(timezone.utc)
    for change in changes:
        old = current.of(change.category)
        enabled = old.enabled if change.enabled is None else change.enabled
        retention_days = old.retention_days if change.keep_retention else change.retention_days
        if (enabled, retention_days) == (old.enabled, old.retention_days):
            continue
        row = rows.get(change.category.value)
        if row is None:
            row = AuditSetting(category=change.category.value)
            rows[row.category] = row
        row.enabled, row.retention_days, row.updated_at, row.updated_by = enabled, retention_days, now, actor_id
        session.add(row)
        before.setdefault(change.category.value, _stored(old))
        after[change.category.value] = {"enabled": enabled, "retention_days": retention_days}
        current = _settings(list(rows.values()))
    # a category changed and changed back within one request is no change
    for name in [name for name in after if after[name] == before[name]]:
        del after[name], before[name]
    await session.flush()
    return SettingsChange(before=before, after=after, settings=current)


async def seed_audit_settings(session: AsyncSession) -> int:
    """Insert the row of every category that has none (on, no retention); the number added. The caller commits."""
    stored = set((await session.exec(select(AuditSetting.category))).all())
    missing = [category for category in AuditCategory if category.value not in stored]
    for category in missing:
        session.add(AuditSetting(category=category.value, enabled=True))
    if missing:
        await session.flush()
    return len(missing)
