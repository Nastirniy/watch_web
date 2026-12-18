"""User presence (online / offline).

A user is online when one of their live sessions (auth/session/sessions.py) was touched within
security.online_threshold_seconds. Sessions are touched by
dependencies.get_current_user on every authenticated request, at most once
per security.activity_touch_interval_seconds.

Presence is exposed through:
- User.last_activity_at (column property, max last_activity of live sessions: models/session_liveness.live_clause)
- User.is_online (property comparing last_activity_at with the cutoff; agrees with online_user_ids_select)
- Post.online_user_count / Post.last_user_activity_at (column properties, live sessions only)
"""
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from sqlalchemy import BindParameter, bindparam
from sqlalchemy import Select as CoreSelect
from sqlalchemy import select as sa_select
from sqlmodel import col

from app.backend.config import settings


def online_threshold_seconds() -> int:
    return int(settings.security.online_threshold_seconds)


def activity_touch_interval_seconds() -> int:
    return int(settings.security.activity_touch_interval_seconds)


def online_cutoff() -> datetime:
    """Aware UTC timestamp; sessions touched at or after it count as online."""
    return datetime.now(timezone.utc) - timedelta(seconds=online_threshold_seconds())


def _as_aware_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def is_recent(last_activity: Optional[datetime]) -> bool:
    """True when last_activity is within the online threshold. Accepts naive (UTC) or aware values."""
    if last_activity is None:
        return False
    return _as_aware_utc(last_activity) >= online_cutoff()


def should_touch(last_activity: Optional[datetime], now: Optional[datetime] = None) -> bool:
    """True when the session's last_activity is older than the touch interval."""
    if last_activity is None:
        return True
    now = now or datetime.now(timezone.utc)
    return (now - _as_aware_utc(last_activity)) >= timedelta(seconds=activity_touch_interval_seconds())


def online_cutoff_param() -> BindParameter[datetime]:
    """Bind parameter evaluated at statement execution, usable inside column properties and filters."""
    return bindparam("presence_online_cutoff", callable_=online_cutoff)


def online_user_ids_select() -> CoreSelect[Tuple[int]]:
    """SELECT user_id FROM user_sessions WHERE live AND touched within the threshold."""
    from app.backend.models.session_liveness import live_clause
    from app.backend.models.user import UserSession
    return sa_select(col(UserSession.user_id)).where(live_clause(),
                                                     col(UserSession.last_activity) >= online_cutoff_param())
