"""Rows of scope_tree_changes older than KEEP_SECONDS, removed by the media worker sweep (the only delete of the table
outside a migration). The rows are versions of the scope tree (models/scope_tree_change.py), never a record.

The newest row always stays. Batches oldest first: the ids of one batch and their removed values in a read of its own
(the rows are never updated, so the values hold while the rows exist), then a DELETE of exactly those ids as the
first statement of its own transaction (a DELETE after a plain read answers 1020 under snapshot isolation), and in
that transaction one new row whose removed is the number of rows removed plus their removed: the rows ever committed,
COUNT(*) + SUM(removed), the version the api processes compare (auth/tree_cache.py), never goes back. When the DELETE
removed fewer rows than listed, another media worker took some of them: the transaction is rolled back (it cannot
know which rows it removed) and the next sweep tries again.
"""
from typing import Dict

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
            rows: Dict[int, int] = {int(row_id): int(carried) for row_id, carried in (await session.exec(
                select(T.id, T.removed).where(T.id < newest, T.created_at < cutoff(connection, keep_seconds))
                .order_by(T.id).limit(batch))).all()}
            await session.commit()
            if not rows:
                return removed
            result = await session.exec(delete(TABLE).where(T.id.in_(sorted(rows))))
            if result.rowcount != len(rows):
                await session.rollback()
                return removed
            session.add(ScopeTreeChange(removed=len(rows) + sum(rows.values())))
            await session.commit()
            removed += len(rows)
            if len(rows) < batch:
                return removed
