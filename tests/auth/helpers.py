"""Helpers of the auth tests: login session rows"""
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.backend.models.user import UserSession


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def make_session_row(last_activity_ago: timedelta, expires_in: timedelta, at: Optional[datetime] = None, created_ago: timedelta = timedelta(0),
        **ended) -> UserSession:
    at = at or utc_now()
    return UserSession(id=uuid.uuid4().hex, user_id=1, last_activity=at - last_activity_ago,
                       expires_at=at + expires_in, created_at=at - created_ago, **ended)


async def make_session(db, user, last_activity_ago=timedelta(0), expires_in=timedelta(hours=8),
                       created_ago=timedelta(0)) -> UserSession:
    session_row = make_session_row(last_activity_ago, expires_in, created_ago=created_ago)
    session_row.user_id = user.id
    db.add(session_row)
    await db.commit()
    await db.refresh(session_row)
    return session_row
