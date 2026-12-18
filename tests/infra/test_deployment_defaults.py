"""Production refuses to start without a usable token keyring; the health host check follows the environment."""
import os

import pytest

from app.backend.auth.tokens.keys import init_keyring
from app.backend.bootstrap.deployment import check_deployment
from app.backend.config import Settings
from tests.auth.helpers import utc_now


def _settings(monkeypatch, environment, keys_dir=None, **env):
    monkeypatch.setenv("MYSETTINGS_APP__ENVIRONMENT", environment)
    if keys_dir is None:
        monkeypatch.delenv("MYSETTINGS_SECURITY__JWT_KEYS_DIR", raising=False)
    else:
        monkeypatch.setenv("MYSETTINGS_SECURITY__JWT_KEYS_DIR", str(keys_dir))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings()


@pytest.mark.parametrize("where", ["not set", "missing directory", "empty directory"])
def test_production_refuses_missing_keyring(monkeypatch, tmp_path, where):
    keys_dir = {"not set": None, "missing directory": tmp_path / "absent", "empty directory": tmp_path}[where]
    settings = _settings(monkeypatch, "production", keys_dir)
    with pytest.raises(RuntimeError) as refused:
        check_deployment(settings)
    assert "\n" not in str(refused.value) and "keyring" in str(refused.value)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_production_refuses_world_readable_keyring(monkeypatch, tmp_path):
    keyring = init_keyring(tmp_path / "keys", utc_now())
    (tmp_path / "keys" / f"{keyring.active.kid}.key").chmod(0o644)
    with pytest.raises(RuntimeError, match="open to other users"):
        check_deployment(_settings(monkeypatch, "production", tmp_path / "keys"))


def test_production_starts_with_keyring(monkeypatch, tmp_path):
    init_keyring(tmp_path / "keys", utc_now())
    settings = _settings(monkeypatch, "production", tmp_path / "keys")
    messages = []
    check_deployment(settings, warn=messages.append)
    assert messages == []


def test_development_warns_once(monkeypatch, tmp_path):
    settings = _settings(monkeypatch, "development", tmp_path / "keys")
    messages = []
    check_deployment(settings, warn=messages.append)
    assert len(messages) == 1 and "development" in messages[0]


def test_health_host_check_defaults_to_on_in_production_only(monkeypatch):
    monkeypatch.delenv("MYSETTINGS_HEALTH__ENABLE_HOST_CHECK", raising=False)
    assert _settings(monkeypatch, "production").health.enable_host_check is True
    assert _settings(monkeypatch, "development").health.enable_host_check is False


def test_health_host_check_can_be_set_explicitly(monkeypatch):
    off = _settings(monkeypatch, "production", MYSETTINGS_HEALTH__ENABLE_HOST_CHECK="false")
    assert off.health.enable_host_check is False


def test_shipped_config_allows_health_only_from_loopback(monkeypatch):
    assert "*" not in _settings(monkeypatch, "production").health.allowed_hosts
