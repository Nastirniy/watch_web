"""Helpers of the auth tests: login session rows, token keyring files, hand-made tokens"""
import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.backend.auth.tokens import signing as token_signing
from app.backend.auth.tokens.keys import STATE_FILE, init_keyring, writer_lock
from app.backend.config import settings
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


def hold_writer_lock(directory: Path, release_after: float) -> threading.Thread:
    """Another thread takes the writer lock of the keyring in `directory` and releases it `release_after` seconds
    later; returns once the lock is held (join the thread to wait for the release)"""
    held = threading.Event()

    def holder() -> None:
        with writer_lock(directory):
            held.set()
            time.sleep(release_after)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(timeout=5), "the writer lock was not taken"
    return thread


def private_key_pem() -> bytes:
    """A fresh Ed25519 private key as PKCS#8 PEM"""
    return Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def use_token_keyring(monkeypatch: pytest.MonkeyPatch, directory: Path, reload_seconds: Optional[float] = None,
                      clock: Optional[Callable[[], float]] = None) -> Path:
    """A new token keyring in `directory` that settings point at for this test (token_signing builds its cache for
    it at the next use); `reload_seconds` sets the re-read interval of that cache (0: every use looks at the state),
    `clock` its monotonic clock"""
    init_keyring(directory, utc_now())
    if reload_seconds is not None:
        monkeypatch.setattr(token_signing, "KEYRING_RELOAD_SECONDS", reload_seconds)
    if clock is not None:
        monkeypatch.setattr(token_signing, "KEYRING_CLOCK", clock)
    monkeypatch.setattr(settings.security, "jwt_keys_dir", str(directory))
    return directory


def valid_token_claims(user_id: int = 7, **changes: Any) -> dict[str, Any]:
    """Claims AuthService accepts for an access token (a change set to None leaves the claim out)"""
    now = int(utc_now().timestamp())
    claims: dict[str, Any] = {
        "sub": str(user_id), "exp": now + 600, "iat": now, "nbf": now, "type": "access",
        "jti": secrets.token_urlsafe(16), "sid": "test-sid",
        "iss": settings.security.token_issuer, "aud": settings.security.token_audience,
    }
    claims.update(changes)
    return {name: value for name, value in claims.items() if value is not None}


def sign_with_active_key(claims: dict[str, Any], headers: Optional[dict[str, Any]] = None) -> str:
    """An EdDSA token signed by the active key of the test keyring; `headers` replace the kid AuthService puts there"""
    active = token_signing.token_keyring().current().active
    assert active.private_key is not None
    chosen = {"kid": active.kid} if headers is None else headers
    return jwt.encode(claims, active.private_key, algorithm="EdDSA", headers=chosen)


def _segment(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def hand_made_token(header: dict[str, Any], claims: dict[str, Any], hmac_secret: Optional[bytes] = None) -> str:
    """A token built without a JWT library: no signature, or HS256 over `hmac_secret` (any bytes, a PEM included,
    which PyJWT refuses to sign with)"""
    signing_input = f"{_segment(json.dumps(header).encode())}.{_segment(json.dumps(claims).encode())}"
    if hmac_secret is None:
        return f"{signing_input}."
    signature = hmac.new(hmac_secret, signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_segment(signature)}"


def sql_statements(engine):
    """(seen, stop): every statement the engine runs, whitespace folded, and "COMMIT" / "ROLLBACK" at each end of a
    transaction"""
    from sqlalchemy import event

    seen: list[str] = []

    def execute(conn, cursor, statement, parameters, context, executemany):
        seen.append(" ".join(statement.split()))

    def commit(conn):
        seen.append("COMMIT")

    def rollback(conn):
        seen.append("ROLLBACK")

    event.listen(engine.sync_engine, "before_cursor_execute", execute)
    event.listen(engine.sync_engine, "commit", commit)
    event.listen(engine.sync_engine, "rollback", rollback)

    def stop():
        event.remove(engine.sync_engine, "before_cursor_execute", execute)
        event.remove(engine.sync_engine, "commit", commit)
        event.remove(engine.sync_engine, "rollback", rollback)
    return seen, stop
