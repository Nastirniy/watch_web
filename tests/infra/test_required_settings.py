"""The database password and the token secret have no default: a configuration without their section stops the start."""
import os

import pytest
from pydantic import ValidationError

from app.backend.config import Settings

SECTIONS = {
    "database": '[database]\npassword = "test-password"\n',
    "security": '[security]\nsecret_key = "test-secret"\n',
}


def _config_with(monkeypatch, tmp_path, sections):
    for key in list(os.environ):
        if key.startswith(("MYSETTINGS_DATABASE__", "MYSETTINGS_SECURITY__")):
            monkeypatch.delenv(key)
    (tmp_path / "config.toml").write_text("".join(SECTIONS[name] for name in sections), encoding="utf-8")
    monkeypatch.chdir(tmp_path)


def test_a_configuration_with_both_sections_loads(monkeypatch, tmp_path):
    _config_with(monkeypatch, tmp_path, ["database", "security"])
    settings = Settings()
    assert settings.database.password == "test-password"
    assert settings.security.secret_key == "test-secret"


@pytest.mark.parametrize("missing", sorted(SECTIONS))
def test_a_configuration_without_a_required_section_is_refused(monkeypatch, tmp_path, missing):
    _config_with(monkeypatch, tmp_path, [name for name in SECTIONS if name != missing])
    with pytest.raises(ValidationError, match=rf"(?is){missing}.*Field required"):
        Settings()
