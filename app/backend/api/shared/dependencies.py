"""Version-neutral FastAPI dependency aliases (no pydantic model here)."""

from typing import Annotated

from fastapi import Depends
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.database import get_session

SessionDep = Annotated[AsyncSession, Depends(get_session)]
