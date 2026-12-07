"""Helpers of the auth tests: login session rows, token keyring files"""
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.backend.auth.token_keys import STATE_FILE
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


def read_keyring_state(directory: Path) -> dict[str, Any]:
    """The token keyring's state file as JSON"""
    return json.loads((directory / STATE_FILE).read_text(encoding="ascii"))


def write_keyring_state(directory: Path, state: dict[str, Any]) -> None:
    """Overwrite the token keyring's state file in place (a test that breaks the keyring on purpose)"""
    (directory / STATE_FILE).write_text(json.dumps(state), encoding="ascii")


def private_key_pem() -> bytes:
    """A fresh Ed25519 private key as PKCS#8 PEM"""
    return Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
