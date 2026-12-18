"""The scope tree a process keeps between requests, keyed by the version of the tree.

Every request needs the whole tree (auth/context.py load_scope_tree: every group and every post, archived ones
included); reading it is most of the work of a request and grows with the data. The tree changes rarely, and every
transaction that changes it inserts a row of scope_tree_changes in the same transaction (models/scope_tree_change.py).
So a request reads only the version of that table in its own snapshot (one statement) and reads the tree again only
when the version differs from the one the cached tree was read under, in that same snapshot.

The version is MAX(id) and the number of rows ever committed, COUNT(*) + SUM(removed): the purge (media worker,
services/scope/tree_changes.py) removes old rows and adds, in the same transaction, one row whose removed counts them.
Why it is never stale: every snapshot sees the commits of an earlier one and more, and the number of rows ever
committed grows by one with every commit that carries a row (a change of the tree, a purge) whatever the order of the
ids (a late commit: an id taken before a higher one and committed after it). Equal numbers mean the same committed
changes of the tree, so the same tree. MAX(id) covers a restore, which puts an older table back (its counter is raised
past the replaced ids, so a new row never meets the MAX of before).

Besides, an entry older than security.scope_tree_cache_seconds is read again whatever the version (a writer that
inserts no row: the previous release during a deploy overlap, a restore); 0 turns the cache off.

A transaction that changed the tree itself (its own row, not committed) reads the tree from the database and leaves
the cache alone: its tree is ahead of every other snapshot. The mark is on the open transaction that wrote the row, so
after a released savepoint it is gone; such a transaction may then store its uncommitted tree, but under its own
version (the new row's id, which no other snapshot can read before the commit), so no other request is served it
stale; a rollback leaves that entry under a version nobody reads. The cached tree is shared by every request of the process:
ScopeTree is frozen and its maps are never changed (its cached properties are pure functions of the maps).

Write paths that decide on the state after their locks (brigades, corps, tree/move_access, services/moves/pending.py,
services/moves/queue.py) keep calling load_scope_tree: their tree must be read after the locks, not at the request's start.
"""
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.tree.scope import ScopeTree
from app.backend.config import settings
from app.backend.models.scope_tree_change import ScopeTreeChange, changed_tree_in_transaction


@dataclass(frozen=True, order=True)
class TreeVersion:
    """The rows of scope_tree_changes ever committed (COUNT(*) + SUM(removed)) and MAX(id); (0, 0) for an empty table.
    A later snapshot has a greater version: changes only grows"""
    changes: int
    last_id: int


@dataclass(frozen=True)
class _Entry:
    version: TreeVersion
    tree: ScopeTree
    read_at: float      # time.monotonic() before the tree was read


async def read_tree_version(session: AsyncSession) -> TreeVersion:
    """The version in the session's snapshot: one statement. MariaDB answers an aggregate of an unsigned BIGINT as a
    Decimal, hence the int()"""
    rows, removed, last_id = (await session.exec(
        select(func.count(), func.coalesce(func.sum(col(ScopeTreeChange.removed)), 0),
               func.coalesce(func.max(col(ScopeTreeChange.id)), 0)).select_from(ScopeTreeChange))).one()
    return TreeVersion(changes=int(rows) + int(removed), last_id=int(last_id))


class ScopeTreeCache:
    """One per process (SCOPE_TREE_CACHE). Concurrent misses each read the tree; the last to finish keeps its entry
    unless the cached one is fresher and newer. loads counts the trees read (tests)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entry: Optional[_Entry] = None
        self.loads = 0

    def clear(self) -> None:
        self._entry = None
        self.loads = 0

    async def _load(self, load: Callable[[], Awaitable[ScopeTree]]) -> ScopeTree:
        self.loads += 1
        return await load()

    async def tree(self, session: AsyncSession, load: Callable[[], Awaitable[ScopeTree]]) -> ScopeTree:
        """The tree as the session's snapshot sees it; load reads it from the database on that session"""
        seconds = settings.security.scope_tree_cache_seconds
        if seconds <= 0:
            return await self._load(load)
        # The read of the version flushes what the session holds: a tree change flushed there marks the transaction
        version = await read_tree_version(session)
        if changed_tree_in_transaction(session.sync_session):
            return await self._load(load)
        now = self._clock()
        entry = self._entry
        if entry is not None and entry.version == version and now - entry.read_at < seconds:
            return entry.tree
        tree = await self._load(load)
        entry = self._entry
        if entry is None or now - entry.read_at >= seconds or entry.version <= version:
            self._entry = _Entry(version=version, tree=tree, read_at=now)
        return tree


SCOPE_TREE_CACHE = ScopeTreeCache()
