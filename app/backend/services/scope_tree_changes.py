"""Rows of scope_tree_changes older than KEEP_SECONDS, removed by the media worker sweep (the only delete of the table
outside a migration). The rows are versions of the scope tree (models/scope_tree_change.py), never a record.

The newest row always stays (the version never goes back to an empty table). Batches oldest first, each in short
transactions: the ids of one batch by the primary key in a read of its own, then a DELETE of exactly those ids as the
first statement of its own transaction (CLAUDE.md, Errors: a DELETE after a plain read answers 1020 under snapshot
isolation), and in that transaction one new row: a purge that removed rows moves MAX(id), so the readers' version
(MAX, COUNT) can never come back to a value they saw before a late commit (auth/tree_cache.py). Two media workers are
safe: a batch the other removed first deletes nothing and adds nothing.
"""
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.models.scope_tree_change import ScopeTreeChange
from app.backend.services.events.reader import cutoff
from app.backend.utils.columns import table_of

KEEP_SECONDS = 600
TABLE = table_of(ScopeTreeChange)
T = TABLE.c


async def remove_old(session_maker: async_sessionmaker[AsyncSession], keep_seconds: int = KEEP_SECONDS,
                     batch: int = 500) -> int:
    """Remove the rows older than keep_seconds but the newest; the number removed"""
    removed = 0
    async with session_maker() as session:
        while True:
            connection = await session.connection()
            newest = select(func.max(T.id)).scalar_subquery()
            ids = [int(row_id) for row_id in (await session.exec(
                select(T.id).where(T.id < newest, T.created_at < cutoff(connection, keep_seconds))
                .order_by(T.id).limit(batch)))]
            await session.commit()
            if not ids:
                return removed
            result = await session.exec(delete(TABLE).where(T.id.in_(ids)))
            if result.rowcount:
                session.add(ScopeTreeChange())
            await session.commit()
            removed += result.rowcount or 0
            if len(ids) < batch:
                return removed
