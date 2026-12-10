"""The settings of the audit log: the switch and the retention of every category (table audit_settings).

A category that is off writes no row (create_audit_log returns None), except the events of ALWAYS_WRITTEN; the
category audit is never off. Publishing an event (services/events) never depends on a switch.

Writers read the settings through load_audit_settings: cached per process for SETTINGS_CACHE_TTL_SECONDS, so another
api worker, the media worker and a CLI keep the old value for up to that long after a change (the process that changed
them sees it at once: invalidate_audit_settings_cache). The read runs on a short session of its own (short_session),
never on the caller's: a plain read inside a write that has not locked its rows yet would take the snapshot of the
transaction (MariaDB 1020, utils/row_locks.py). While one caller reads again, the others of the process keep the
value they have.

The routes read and change the rows themselves (read_audit_settings, change_audit_settings). No FastAPI.
"""
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AsyncIterator, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.audit import SWITCHABLE, AuditCategory, AuditEvent, is_switchable
from app.backend.enums.errors import ErrorCode
from app.backend.errors.coded import CodedError
from app.backend.models.audit_settings import AuditSetting
from app.backend.utils.row_locks import lock_all, start_write

SETTINGS_CACHE_TTL_SECONDS = 15.0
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


@asynccontextmanager
async def short_session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """A session of its own on the engine of the caller's session, closed at the end: its read is no statement of the
    caller's transaction"""
    async with AsyncSession(session.bind, expire_on_commit=False) as own:
        yield own


_cache: Tuple[float, Optional[AuditSettings]] = (0.0, None)
# Bumped by every invalidate: a read that began before one must not be stored (it may predate the change)
_generation = 0
_reading = False


def invalidate_audit_settings_cache() -> None:
    global _cache, _generation
    _generation += 1
    _cache = (0.0, None)


async def load_audit_settings(session: AsyncSession) -> AuditSettings:
    """The settings a writer goes by: cached for SETTINGS_CACHE_TTL_SECONDS; read again on a short session of its own
    on the engine of session, which is not touched"""
    global _cache, _reading
    expires, cached = _cache
    if cached is not None and (time.monotonic() < expires or _reading):
        return cached       # fresh, or another caller of this process is reading them again right now
    generation = _generation
    _reading = True
    try:
        async with short_session(session) as own:
            loaded = await read_audit_settings(own)
    finally:
        _reading = False
    if generation == _generation:
        _cache = (time.monotonic() + SETTINGS_CACHE_TTL_SECONDS, loaded)
    return loaded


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
