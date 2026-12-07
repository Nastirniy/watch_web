"""unique_violation_as: a unique violation of a flush or commit answered as a problem. The classification is
utils/db_errors.py, which services read too."""
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.errors import ProblemType
from app.backend.utils.db_errors import is_unique_violation


@asynccontextmanager
async def unique_violation_as(session: AsyncSession, code: ProblemType, **params: Any) -> AsyncIterator[None]:
    """Run the flush / commit inside; a unique violation (two requests passed the same SELECT check) rolls the
    session back and answers `code`. Any other IntegrityError is not this failure and propagates (global 500)."""
    from app.backend.errors.problems import ApiError

    try:
        yield
    except IntegrityError as exc:
        await session.rollback()
        if not is_unique_violation(exc):
            raise
        raise ApiError(code, **params) from exc
