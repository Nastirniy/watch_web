"""The database password has no default: a configuration without its section stops the start. The token settings
all have defaults (the keys live in the keyring, never in a setting), so the [security] table may be left out."""
import os
import re

import pytest
from pydantic import ValidationError

from app.backend.config import AppConfig, Settings
from app.backend.enums.general import AppEnvironment
from tests.paths import PROJECT_ROOT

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


def test_an_old_secret_key_is_ignored_with_the_ordinary_warning(monkeypatch, tmp_path, capsys):
    """No release reads SECRET_KEY any more: left in the file or the environment it warns once and never stops"""
    _config_with(monkeypatch, tmp_path, ["database"])
    config = tmp_path / "config.toml"
    config.write_text(config.read_text(encoding="utf-8") + '[security]\nsecret_key = "old-from-file"\n',
                      encoding="utf-8")
    monkeypatch.setenv("MYSETTINGS_SECURITY__SECRET_KEY", "old-from-environment")
    settings = Settings()
    out = capsys.readouterr().out
    assert out.count("WARNING: unknown setting security.secret_key is ignored") == 1
    assert "old-from" not in out
    assert not hasattr(settings.security, "secret_key")


@pytest.mark.parametrize("variable", ["MYSETTINGS_SECURITY__ALGORITHM", "MYSETTINGS_SECURITY__SECRET_KEYS"])
def test_other_unknown_security_key_still_warns(monkeypatch, tmp_path, capsys, variable):
    _config_with(monkeypatch, tmp_path, ["database"])
    monkeypatch.setenv(variable, "x")
    Settings()
    name = variable.removeprefix("MYSETTINGS_").lower().replace("__", ".")
    assert f"unknown setting {name} is ignored" in capsys.readouterr().out


@pytest.mark.parametrize("environment", [member.value for member in AppEnvironment])
def test_every_known_environment_loads(monkeypatch, tmp_path, environment):
    _config_with(monkeypatch, tmp_path, ["database"])
    monkeypatch.setenv("MYSETTINGS_APP__ENVIRONMENT", environment)
    assert Settings().app.environment == environment


@pytest.mark.parametrize("environment", ["Production", "PRODUCTION", "production ", "prod", "Development", "testing",
                                         ""])
def test_an_unknown_or_mis_cased_environment_is_refused(monkeypatch, tmp_path, environment):
    """A typo must stop the start: anything but "production" would run the development login and keyring"""
    _config_with(monkeypatch, tmp_path, ["database"])
    monkeypatch.setenv("MYSETTINGS_APP__ENVIRONMENT", environment)
    with pytest.raises(ValidationError, match="app.environment must be one of development, production"):
        Settings()


@pytest.mark.parametrize("path", ["app/config.toml", "Dockerfile", ".env.example", "tests/docker/compose.test.yml"])
def test_shipped_files_set_a_known_environment(path):
    text = (PROJECT_ROOT / path).read_text(encoding="utf-8")
    values = re.findall(r"(?:MYSETTINGS_APP__ENVIRONMENT[=:]\s*|^environment = \")([a-z]+)", text, re.MULTILINE)
    assert values, f"{path} sets no environment"
    for value in values:
        assert AppConfig(environment=value).environment == value
