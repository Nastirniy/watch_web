"""Write transactions that begin with their row locks.

MariaDB 11.6+ (innodb_snapshot_isolation, on by default) refuses a write to, or a locking read of, a row that
changed after the transaction's snapshot was taken: error 1020, "Record has changed since last read". The snapshot is
taken by the first plain read of a transaction, and a request reads before its handler runs (authentication, the
auth context), so a write that locked its row afterwards lost every race with a 500 (live race test, 2026-10-19).

lock_first ends that read-only transaction and makes the lock the first statement of a new one. A losing request
then waits for the winner, reads its committed result, and answers from it like any other request (404 already
archived, 409 already revoked). Later locks of the same write use lock. A rule that spans rows (the last
assignment of a user, the last administrator) holds only when every write that can break it takes the same lock
first: the plain reads that check it then start after the previous writer committed.

MySQL takes the same path (it never raises 1020, the locks serialise the writes there as well).
"""
from typing import TYPE_CHECKING, Iterable, List, Optional, Type, TypeVar, TypeVarTuple, Union, overload

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import Select, SelectOfScalar

if TYPE_CHECKING:
    # For the type checker only: at runtime the models package imports auth/sessions.py, which imports this module
    from app.backend.models.post import Post
    from app.backend.models.scope_group import ScopeGroup

    # The tables locked by id in batches (the moves: scope groups top down, then their posts); a new one joins here
    IdLockedTable = Union[Type[Post], Type[ScopeGroup]]

T = TypeVar("T")
Ts = TypeVarTuple("Ts")

# Ids of one locking read by primary key. A long list is another query: MariaDB scans the whole index for it, and
# rewrites one of 1000 values into a join (in_predicate_conversion_threshold), and a locking read holds what it scans.
LOCK_BATCH = 100


async def start_write(session: AsyncSession) -> None:
    """End the transaction the request's reads opened, so that the next statement starts a new one. Only before
    the first change of the request: committing a session with changes would commit half of a write."""
    if session.new or session.dirty or session.deleted:
        raise RuntimeError("start_write after a change of the request: it would commit half of the write")
    if session.in_transaction():
        await session.commit()


@overload
def locking(query: SelectOfScalar[T], shared: bool = False) -> SelectOfScalar[T]: ...


@overload
def locking(query: Select[*Ts], shared: bool = False) -> Select[*Ts]: ...


def locking(query: Union[SelectOfScalar[T], Select[*Ts]], shared: bool = False) -> Union[SelectOfScalar[T], Select[*Ts]]:
    """query as a locking read of the committed rows: FOR UPDATE, or with shared=True a shared lock (LOCK IN SHARE
    MODE on MariaDB): readers of the row that must see it unchanged until they commit, side by side. The query is
    the select of one entity or column (select()) or of a row of columns (select() up to four, past that
    utils/columns.select_columns); T is one result row."""
    return query.with_for_update(read=shared).execution_options(populate_existing=True)


@overload
async def lock(session: AsyncSession, query: SelectOfScalar[T], shared: bool = False) -> Optional[T]: ...


@overload
async def lock(session: AsyncSession, query: Select[*Ts], shared: bool = False) -> Optional[tuple[*Ts]]: ...


async def lock(
    session: AsyncSession, query: Union[SelectOfScalar[T], Select[*Ts]], shared: bool = False
) -> Union[T, tuple[*Ts], None]:
    """The first row of query, locked (FOR UPDATE, or shared) and as committed: the copy the session holds from an
    earlier read is overwritten (populate_existing). Inside a write that began with lock_first."""
    return (await session.exec(locking(query, shared))).first()


@overload
async def lock_all(session: AsyncSession, query: SelectOfScalar[T], shared: bool = False) -> List[T]: ...


@overload
async def lock_all(session: AsyncSession, query: Select[*Ts], shared: bool = False) -> List[tuple[*Ts]]: ...


async def lock_all(
    session: AsyncSession, query: Union[SelectOfScalar[T], Select[*Ts]], shared: bool = False
) -> Union[List[T], List[tuple[*Ts]]]:
    """Every row of query, locked (FOR UPDATE, or shared) and as committed; give the query an ORDER BY id so that
    every writer locks the rows in the same order. Inside a write that began with lock_first."""
    # Two branches only so that each overload of exec is typed on its own: the same statement either way
    if isinstance(query, SelectOfScalar):
        return list((await session.exec(locking(query, shared))).all())
    return list((await session.exec(locking(query, shared))).all())


async def lock_ids(session: AsyncSession, table: "IdLockedTable", ids: Iterable[int]) -> None:
    """These rows locked by primary key, really in id order (point lookups, no gap locks): the order several writers
    can agree on. Inside a write that began with lock_first. An ORM statement over the model's column: the session
    flushes its pending changes before the lock (autoflush), as for every other lock here."""
    key = col(table.id)
    ordered = sorted(set(ids))
    for start in range(0, len(ordered), LOCK_BATCH):
        await lock_all(session, select(key).with_hint(table, "FORCE INDEX (PRIMARY)", "mysql")
                       .where(key.in_(ordered[start:start + LOCK_BATCH])).order_by(key))


@overload
async def lock_first(session: AsyncSession, query: SelectOfScalar[T], shared: bool = False) -> Optional[T]: ...


@overload
async def lock_first(session: AsyncSession, query: Select[*Ts], shared: bool = False) -> Optional[tuple[*Ts]]: ...


async def lock_first(
    session: AsyncSession, query: Union[SelectOfScalar[T], Select[*Ts]], shared: bool = False
) -> Union[T, tuple[*Ts], None]:
    """The first statement of a write transaction: the row of query locked and as committed (see the module)"""
    await start_write(session)
    return await lock(session, query, shared)
