"""The jwt_keys operator tool: init, rotate, prune, status, check"""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest

from app.backend.auth.tokens.keys import STATE_FILE, activate_pending, add_pending, load_keyring
from app.backend.cli import jwt_keys
from tests.auth.helpers import read_keyring_state, utc_now, write_keyring_state


@pytest.fixture(autouse=True)
def _no_keyring_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*jwt_keys.ENV_DIRECTORIES, jwt_keys.ENVIRONMENT_VARIABLE):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def keys_dir(tmp_path: Path) -> Path:
    return tmp_path / "keys"


def _init(keys_dir: Path) -> None:
    assert jwt_keys.main(["init", "--dir", str(keys_dir)]) == 0


def _rotate(keys_dir: Path) -> str:
    assert jwt_keys.main(["rotate", "--dir", str(keys_dir), "--wait-seconds", "0"]) == 0
    return read_keyring_state(keys_dir)["active"]


def test_init_then_check_ok(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    assert jwt_keys.main(["check", "--dir", str(keys_dir)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert load_keyring(keys_dir, check_permissions=False).active.private_key is not None


def test_check_fails_with_one_line_on_missing_keyring(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert jwt_keys.main(["check", "--dir", str(keys_dir)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 1 and lines[0].startswith("jwt_keys: ")
    assert "Traceback" not in captured.err


def test_rotate_switches_active_and_retires_old_public_only(keys_dir: Path,
                                                            capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    old = read_keyring_state(keys_dir)["active"]
    capsys.readouterr()
    assert jwt_keys.main(["rotate", "--dir", str(keys_dir), "--wait-seconds", "0"]) == 0
    new = read_keyring_state(keys_dir)["active"]
    assert capsys.readouterr().out == f"{new}\n"
    assert new != old
    assert (keys_dir / f"{new}.key").exists()
    assert (keys_dir / f"{old}.pub").exists()
    assert not (keys_dir / f"{old}.key").exists()
    keyring = load_keyring(keys_dir, check_permissions=False)
    assert keyring.pending is None and keyring.keys[old].private_key is None


def test_prune_default_keeps_recent_retired(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    old = read_keyring_state(keys_dir)["active"]
    _rotate(keys_dir)
    capsys.readouterr()
    assert jwt_keys.main(["prune", "--dir", str(keys_dir)]) == 0
    assert capsys.readouterr().out == "0\n"
    assert old in read_keyring_state(keys_dir)["keys"]


def test_prune_default_removes_a_key_retired_long_ago(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    old = read_keyring_state(keys_dir)["active"]
    _rotate(keys_dir)
    state = read_keyring_state(keys_dir)
    long_ago = datetime.now(timezone.utc) - timedelta(days=30)
    state["keys"][old] = {"created_at": (long_ago - timedelta(days=1)).isoformat(), "retired_at": long_ago.isoformat()}
    write_keyring_state(keys_dir, state)
    capsys.readouterr()
    assert jwt_keys.main(["status", "--dir", str(keys_dir)]) == 0
    assert f"would_prune={old}" in capsys.readouterr().out.splitlines()
    assert jwt_keys.main(["prune", "--dir", str(keys_dir)]) == 0
    assert capsys.readouterr().out == "1\n"
    assert old not in read_keyring_state(keys_dir)["keys"]


def test_prune_now_removes_retired(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    old = read_keyring_state(keys_dir)["active"]
    new = _rotate(keys_dir)
    capsys.readouterr()
    assert jwt_keys.main(["prune", "--dir", str(keys_dir), "--now"]) == 0
    assert capsys.readouterr().out == "1\n"
    assert not (keys_dir / f"{old}.pub").exists()
    assert list(read_keyring_state(keys_dir)["keys"]) == [new]


def test_status_prints_no_key_material(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    old = read_keyring_state(keys_dir)["active"]
    new = _rotate(keys_dir)
    capsys.readouterr()
    assert jwt_keys.main(["status", "--dir", str(keys_dir)]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert f"active={new}" in lines
    assert "pending=" in lines
    assert "would_prune=" in lines
    assert sum(line.startswith("key=") for line in lines) == 2
    assert any(line.startswith(f"key={old} created=") and "retired=2" in line for line in lines)
    assert "BEGIN" not in out and "MC4C" not in out and "MCow" not in out
    for path in keys_dir.glob("*.key"):
        body = "".join(path.read_text(encoding="ascii").splitlines()[1:-1])
        assert body not in out


def test_check_if_configured_without_dir_is_silent_in_development(monkeypatch: pytest.MonkeyPatch,
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("MYSETTINGS_APP__ENVIRONMENT", "development")
    assert jwt_keys.main(["check", "--if-configured"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


@pytest.mark.parametrize("environment", [None, "production", "prod", "staging"])
def test_check_if_configured_without_dir_refuses_production(monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str],
                                                            environment: Optional[str]) -> None:
    if environment is not None:
        monkeypatch.setenv("MYSETTINGS_APP__ENVIRONMENT", environment)
    assert jwt_keys.main(["check", "--if-configured"]) == 2
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and err.startswith("jwt_keys: ") and "MYSETTINGS_SECURITY__JWT_KEYS_DIR" in err


def test_check_without_dir_and_not_if_configured_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert jwt_keys.main(["check"]) == 2
    assert capsys.readouterr().err.startswith("jwt_keys: ")


@pytest.mark.parametrize("variable", ["JWT_KEYS_DIR", "MYSETTINGS_SECURITY__JWT_KEYS_DIR"])
def test_dir_falls_back_to_the_environment(keys_dir: Path, monkeypatch: pytest.MonkeyPatch, variable: str,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv(variable, str(keys_dir))
    assert jwt_keys.main(["init"]) == 0
    assert (keys_dir / STATE_FILE).exists()
    assert jwt_keys.main(["check", "--if-configured"]) == 0
    assert capsys.readouterr().err == ""


def test_the_api_setting_wins_over_the_tool_variable(keys_dir: Path, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYSETTINGS_SECURITY__JWT_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("JWT_KEYS_DIR", str(tmp_path / "other"))
    assert jwt_keys.main(["init"]) == 0
    assert (keys_dir / STATE_FILE).exists() and not (tmp_path / "other").exists()


def test_an_empty_dir_argument_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        jwt_keys.main(["check", "--dir", ""])
    assert raised.value.code == 2


def test_rotate_resumes_a_pending_key(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    pending = add_pending(keys_dir, utc_now()).pending
    assert pending is not None
    capsys.readouterr()
    assert jwt_keys.main(["rotate", "--dir", str(keys_dir), "--wait-seconds", "0"]) == 0
    assert capsys.readouterr().out == f"{pending.kid}\n"
    state = read_keyring_state(keys_dir)
    assert state["active"] == pending.kid and state["pending"] is None and len(state["keys"]) == 2


def test_a_second_rotation_that_resumed_fails_cleanly_at_activate(keys_dir: Path, monkeypatch: pytest.MonkeyPatch,
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    pending = add_pending(keys_dir, utc_now()).pending
    assert pending is not None
    capsys.readouterr()

    def other_rotation_finishes(seconds: float) -> None:
        activate_pending(keys_dir, utc_now())

    monkeypatch.setattr(jwt_keys.time, "sleep", other_rotation_finishes)
    assert jwt_keys.main(["rotate", "--dir", str(keys_dir), "--wait-seconds", "1"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "jwt_keys: no pending token key to activate\n"
    assert read_keyring_state(keys_dir)["active"] == pending.kid


def test_rotate_interrupted_during_the_wait_prints_one_line(keys_dir: Path, monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(jwt_keys.time, "sleep", interrupt)
    assert jwt_keys.main(["rotate", "--dir", str(keys_dir), "--wait-seconds", "1"]) == 130
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "jwt_keys: rotation interrupted; run rotate again to finish it\n"
    assert read_keyring_state(keys_dir)["pending"] is not None


@pytest.mark.parametrize("arguments", [
    ["rotate", "--wait-seconds", "nan"], ["rotate", "--wait-seconds", "inf"], ["rotate", "--wait-seconds", "-5"],
    ["rotate", "--wait-seconds", "86401"], ["rotate", "--wait-seconds", "1e999"],
    ["prune", "--retired-days", "0"], ["prune", "--retired-days", "-1"], ["prune", "--retired-days", "36501"],
    ["prune", "--retired-days", "99999999999999999999"],
])
def test_bounded_arguments_are_refused_before_the_keyring_is_touched(keys_dir: Path, arguments: list[str]) -> None:
    _init(keys_dir)
    before = read_keyring_state(keys_dir)
    with pytest.raises(SystemExit) as raised:
        jwt_keys.main([*arguments, "--dir", str(keys_dir)])
    assert raised.value.code == 2
    assert read_keyring_state(keys_dir) == before


def test_dir_option_wins_over_the_environment(keys_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYSETTINGS_SECURITY__JWT_KEYS_DIR", str(tmp_path / "other"))
    _init(keys_dir)
    assert (keys_dir / STATE_FILE).exists() and not (tmp_path / "other").exists()


@pytest.mark.parametrize("command", [["init"], ["rotate", "--wait-seconds", "0"], ["prune"]])
def test_changing_commands_refuse_root(keys_dir: Path, monkeypatch: pytest.MonkeyPatch, command: list[str],
                                       capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(jwt_keys, "_effective_uid", lambda: 0)
    assert jwt_keys.main([*command, "--dir", str(keys_dir)]) == 2
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and err.startswith("jwt_keys: ") and "root" in err
    assert not keys_dir.exists()


def test_status_and_check_run_as_root(keys_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _init(keys_dir)
    monkeypatch.setattr(jwt_keys, "_effective_uid", lambda: 0)
    assert jwt_keys.main(["status", "--dir", str(keys_dir)]) == 0
    assert jwt_keys.main(["check", "--dir", str(keys_dir)]) == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_check_refuses_a_group_writable_directory(keys_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _init(keys_dir)
    keys_dir.chmod(0o770)
    assert jwt_keys.main(["check", "--dir", str(keys_dir)]) == 2
    assert capsys.readouterr().err.startswith("jwt_keys: ")


def test_rotate_default_wait_exceeds_the_reload_interval() -> None:
    assert jwt_keys.DEFAULT_WAIT_SECONDS > jwt_keys.RELOAD_SECONDS
