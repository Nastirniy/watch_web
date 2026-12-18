"""When a login session is live: the lifetimes from settings.security and the SQL condition (live_clause).

In the models package because the presence column properties (presence_properties.py, attached when
app.backend.models is imported) are built on live_clause: with it here they need nothing from auth/session/sessions.py, which
imports the models, so importing auth/session/sessions.py or the models first gives the same result (the cold-import cases
in tests/infra/test_module_imports.py). The other auth modules the models read (auth/session/presence.py, auth/tree/scope.py)
import no model at module level and must stay so. auth/session/sessions.py computes the same state in Python (session_state)
from these lifetimes.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import ColumnElement, bindparam
from sqlmodel import col

from app.backend.config import settings
from app.backend.models.user import UserSession

_NO_CAP = datetime(1970, 1, 1, tzinfo=timezone.utc)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def idle_timeout() -> timedelta:
    return timedelta(minutes=settings.security.session_idle_timeout_minutes)


def session_cap() -> Optional[timedelta]:
    """The absolute limit since the login, or None (security.session_max_hours = 0: activity keeps it alive)"""
    hours = settings.security.session_max_hours
    return timedelta(hours=hours) if hours else None


def _idle_cutoff() -> datetime:
    return utc_now() - idle_timeout()


def _hard_cutoff() -> datetime:
    cap = session_cap()
    return utc_now() - cap if cap is not None else _NO_CAP


def live_clause() -> ColumnElement[bool]:
    """SQL condition of a live session, evaluated at statement execution (usable in column properties)"""
    return (
        col(UserSession.ended_at).is_(None)
        & (col(UserSession.expires_at) > bindparam("session_now", callable_=utc_now))
        & (col(UserSession.last_activity) > bindparam("session_idle_cutoff", callable_=_idle_cutoff))
        & (col(UserSession.created_at) > bindparam("session_hard_cutoff", callable_=_hard_cutoff))
    )
