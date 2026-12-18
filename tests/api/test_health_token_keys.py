"""/health: the token_keys part (spec 2026-12-08-jwt-eddsa-keys-design, "Rotation visible in /health"). /health is
relatively public, so the part says only whether the rotation is overdue: never a kid, a key age, a date, a count of
keys or the directory. /health/ready ignores it."""
from datetime import datetime, timedelta, timezone

import pytest

from app.backend.api.system import health_checks
from app.backend.auth.tokens import signing as token_signing
from app.backend.auth.tokens.keys import STATE_FILE
from app.backend.config import settings
from app.backend.enums.routes import SystemRoutes
from app.backend.utils.alembic_history import code_head
from tests.api.helpers import set_schema_state, use_keyring_created_at
from tests.helpers import make_admin


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    monkeypatch.setattr(settings.health, "enable_rate_limit", False)
    health_checks.reset_readiness_cache()
    yield
    health_checks.reset_readiness_cache()


@pytest.fixture
def overdue_keyring(monkeypatch, tmp_path):
    """A keyring whose active key was created token_key_rotation_days + 8 days ago (one day past the margin)"""
    created_at = datetime.now(timezone.utc) - timedelta(days=settings.security.token_key_rotation_days + 8)
    return use_keyring_created_at(monkeypatch, tmp_path / "old-keyring", created_at)


async def health(client) -> dict:
    response = await client.get(SystemRoutes.HEALTH.value)
    assert response.status_code == 200, response.text
    return response.json()


async def test_health_token_keys_healthy(client, db):
    await make_admin(db)          # the authorization part needs a system administrator
    body = await health(client)
    assert body["token_keys"] == {"status": "healthy", "rotation_overdue": False}
    assert body["status"] == "healthy"


async def test_health_token_keys_overdue_degrades(client, db, overdue_keyring):
    await make_admin(db)
    body = await health(client)
    assert body["token_keys"] == {"status": "degraded", "rotation_overdue": True}
    assert body["status"] == "degraded"


async def test_health_token_keys_reveals_nothing_else(client, db, overdue_keyring):
    response = await client.get(SystemRoutes.HEALTH.value)
    assert set(response.json()["token_keys"]) == {"status", "rotation_overdue"}
    kid = token_signing.token_keyring().current().active.kid
    assert kid not in response.text
    assert overdue_keyring.name not in response.text


async def test_health_token_keys_degraded_when_the_keyring_can_no_longer_be_read(client, db, monkeypatch, tmp_path):
    """The api keeps signing with the keyring it loaded, but a restart would fail: degraded until a good re-read"""
    await make_admin(db)
    directory = use_keyring_created_at(monkeypatch, tmp_path / "breaking", datetime.now(timezone.utc))
    monkeypatch.setattr(token_signing, "KEYRING_RELOAD_SECONDS", 0.0)
    assert (await health(client))["token_keys"] == {"status": "healthy", "rotation_overdue": False}

    good_state = (directory / STATE_FILE).read_text(encoding="ascii")
    (directory / STATE_FILE).write_text("{broken", encoding="ascii")
    body = await health(client)
    assert body["token_keys"] == {"status": "degraded", "rotation_overdue": False}
    assert body["status"] == "degraded"
    assert directory.name not in str(body) and "broken" not in str(body)

    (directory / STATE_FILE).write_text(good_state, encoding="ascii")
    body = await health(client)
    assert body["token_keys"] == {"status": "healthy", "rotation_overdue": False}
    assert body["status"] == "healthy"


async def test_health_token_keys_absent_without_keyring(client, db, monkeypatch, tmp_path):
    """No keyring can be read: the part is absent, the answer stays 200 and never carries the error"""
    empty = tmp_path / "no-keyring"
    empty.mkdir()
    monkeypatch.setattr(settings.security, "jwt_keys_dir", str(empty))
    response = await client.get(SystemRoutes.HEALTH.value)
    assert response.status_code == 200, response.text
    assert response.json()["token_keys"] is None
    assert empty.name not in response.text and "keyring" not in response.text


async def test_ready_ignores_token_keys(client, engine, overdue_keyring):
    await set_schema_state(engine, code_head())
    response = await client.get(SystemRoutes.HEALTH_READY.value)
    assert response.status_code == 200, response.text
    assert "token_keys" not in response.json()
