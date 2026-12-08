"""The database password has no default: a configuration without its section stops the start. The token settings
all have defaults (the keys live in the keyring, never in a setting), so the [security] table may be left out."""
import os

import pytest
from pydantic import ValidationError

from app.backend.config import Settings

SECTIONS = {
    "database": '[database]\npassword = "test-password"\n',
}


def _config_with(monkeypatch, tmp_path, sections):
    for key in list(os.environ):
        if key.startswith(("MYSETTINGS_DATABASE__", "MYSETTINGS_SECURITY__")):
            monkeypatch.delenv(key)
    (tmp_path / "config.toml").write_text("".join(SECTIONS[name] for name in sections), encoding="utf-8")
    monkeypatch.chdir(tmp_path)


def test_a_configuration_without_a_security_table_loads(monkeypatch, tmp_path):
    _config_with(monkeypatch, tmp_path, ["database"])
    settings = Settings()
    assert settings.database.password == "test-password"
    assert settings.security.jwt_keys_dir == ""
    assert settings.security.token_issuer == "watch-web"
    assert settings.security.token_audience == "watch-web-api"
    assert settings.security.token_key_rotation_days == 30


def test_token_key_rotation_days_is_at_least_one(monkeypatch, tmp_path):
    _config_with(monkeypatch, tmp_path, ["database"])
    monkeypatch.setenv("MYSETTINGS_SECURITY__TOKEN_KEY_ROTATION_DAYS", "0")
    with pytest.raises(ValidationError, match="token_key_rotation_days"):
        Settings()


@pytest.mark.parametrize("missing", sorted(SECTIONS))
def test_a_configuration_without_a_required_section_is_refused(monkeypatch, tmp_path, missing):
    _config_with(monkeypatch, tmp_path, [name for name in SECTIONS if name != missing])
    with pytest.raises(ValidationError, match=rf"(?is){missing}.*Field required"):
        Settings()


def test_rollback_only_secret_key_is_silent(monkeypatch, tmp_path, capsys):
    """The variable stays in .env for a rollback to a release before EdDSA; this release never reads it"""
    _config_with(monkeypatch, tmp_path, ["database"])
    monkeypatch.setenv("MYSETTINGS_SECURITY__SECRET_KEY", "a-secret-of-the-previous-release")
    settings = Settings()
    assert "unknown setting" not in capsys.readouterr().out
    assert not hasattr(settings.security, "secret_key")


@pytest.mark.parametrize("variable", ["MYSETTINGS_SECURITY__ALGORITHM", "MYSETTINGS_SECURITY__SECRET_KEYS"])
def test_other_unknown_security_key_still_warns(monkeypatch, tmp_path, capsys, variable):
    _config_with(monkeypatch, tmp_path, ["database"])
    monkeypatch.setenv(variable, "x")
    Settings()
    name = variable.removeprefix("MYSETTINGS_").lower().replace("__", ".")
    assert f"unknown setting {name} is ignored" in capsys.readouterr().out
