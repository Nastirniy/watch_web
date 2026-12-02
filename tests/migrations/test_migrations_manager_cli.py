"""cli/migrations_manager.py main(): a command that fails the way a command fails (alembic, the database, a designed
start refusal) is one "Command failed" line and exit 1; anything else is a bug and shows its traceback."""
import sys

import pytest
from alembic.util import CommandError
from loguru import logger
from sqlalchemy.exc import OperationalError

from app.backend.bootstrap.pki import PkiSettingsError
from app.backend.cli import migrations_manager


def _raises(failure):
    def fail(*args, **kwargs):
        raise failure
    return fail


@pytest.fixture
def lines():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record["message"]), level="ERROR", format="{message}")
    yield captured
    logger.remove(sink)


@pytest.mark.parametrize("failure", [
    CommandError("Can't locate revision identified by 'zzz'"),
    OperationalError("SELECT 1", {}, Exception("Can't connect to server")),
    RuntimeError("GET_LOCK of schema lock watch_web_schema failed"),
    PkiSettingsError("pki.ca_cert_path is not readable"),
], ids=["alembic", "database", "start-refusal", "start-refusal-subclass"])
def test_a_command_failure_is_one_line_and_exit_1(monkeypatch, lines, failure):
    monkeypatch.setattr(migrations_manager, "show_current", _raises(failure))
    monkeypatch.setattr(sys, "argv", ["migrations_manager", "current"])
    with pytest.raises(SystemExit) as exited:
        migrations_manager.main()
    assert exited.value.code == 1
    assert lines == [f"Command failed: {failure}"]


def test_a_bug_shows_its_traceback(monkeypatch, lines):
    monkeypatch.setattr(migrations_manager, "show_current", _raises(TypeError("bug")))
    monkeypatch.setattr(sys, "argv", ["migrations_manager", "current"])
    with pytest.raises(TypeError):
        migrations_manager.main()
    assert lines == []
