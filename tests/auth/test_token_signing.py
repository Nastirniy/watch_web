"""The keyring of the process (auth/tokens/signing.py): where it lives, the development keyring, threads."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from loguru import logger

from app.backend.auth.service import AuthService
from app.backend.auth.tokens import signing as token_signing
from app.backend.auth.tokens.keys import (
    STATE_FILE,
    KeyringError,
    activate_pending,
    add_pending,
    load_keyring,
    writer_lock,
)
from app.backend.auth.tokens.signing import development_keys_directory, keys_directory, token_keyring
from app.backend.config import settings
from app.backend.enums.general import AppEnvironment
from tests.auth.helpers import use_token_keyring, utc_now


@pytest.fixture
def development_home(monkeypatch, tmp_path):
    """The per-user data directory of the development keyring is tmp_path; jwt_keys_dir is empty"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.DEVELOPMENT.value)
    monkeypatch.setattr(settings.security, "jwt_keys_dir", "")
    return tmp_path


def _info_lines():
    records = []
    sink = logger.add(lambda message: records.append(message.record["message"]), level="INFO", format="{message}")
    return records, sink


def test_configured_directory_is_used_as_is(monkeypatch, tmp_path):
    monkeypatch.setattr(settings.security, "jwt_keys_dir", str(tmp_path / "keys"))
    assert keys_directory(settings) == tmp_path / "keys"
    assert not (tmp_path / "keys").exists()          # a configured directory is never created


def test_production_needs_the_directory_setting(monkeypatch, production):
    monkeypatch.setattr(settings.security, "jwt_keys_dir", "")
    with pytest.raises(KeyringError, match="jwt_keys_dir"):
        keys_directory(settings)


def test_development_keyring_is_created_once_outside_the_repository(development_home):
    records, sink = _info_lines()
    try:
        first = keys_directory(settings)
        second = keys_directory(settings)
    finally:
        logger.remove(sink)
    assert first == second == development_keys_directory() == development_home / "watch-web" / "jwt-keys"
    load_keyring(first, check_permissions=False)
    created = [text for text in records if "development token keyring" in text]
    assert len(created) == 1 and "\n" not in created[0]


def test_development_workers_starting_at_once_share_one_keyring(development_home):
    workers = 6
    start = threading.Barrier(workers)

    def worker(_):
        start.wait()
        return keys_directory(settings)

    with ThreadPoolExecutor(workers) as pool:
        directories = list(pool.map(worker, range(workers)))
    assert len(set(directories)) == 1
    keyring = load_keyring(directories[0], check_permissions=False)
    assert sorted(path.name for path in directories[0].glob("*.key")) == [f"{keyring.active.kid}.key"]


def test_tokens_in_development_use_the_development_keyring(development_home):
    token = AuthService.create_access_token(7, session_id="s")
    assert AuthService.verify_token(token, "access") is not None
    assert token_keyring().current().active.kid == load_keyring(
        development_keys_directory(), check_permissions=False).active.kid


def test_the_cache_follows_the_directory_setting(monkeypatch, tmp_path):
    first = token_keyring()
    use_token_keyring(monkeypatch, tmp_path / "keys")
    assert token_keyring() is not first
    assert token_keyring() is token_keyring()


def test_threads_verify_across_a_reload(monkeypatch, tmp_path):
    """Callers in FastAPI's threadpool never break the cache: threads that meet a rotated keyring at once all reload
    it and every token verifies. (The rotation runs before the threads: Windows refuses to replace a file another
    thread has open, which the POSIX servers allow.)"""
    directory = use_token_keyring(monkeypatch, tmp_path / "keys", reload_seconds=0)
    old = AuthService.create_access_token(7, session_id="s")
    add_pending(directory, utc_now())
    pending = token_keyring().current().pending
    activate_pending(directory, utc_now())
    threads = 8
    start = threading.Barrier(threads)

    def verify_all(_):
        start.wait()
        new = AuthService.create_access_token(7, session_id="s")
        return all(AuthService.verify_token(token, "access") is not None for token in [old, new] * 30)

    with ThreadPoolExecutor(threads) as pool:
        assert all(pool.map(verify_all, range(threads)))
    assert pending is not None and token_keyring().current().active.kid == pending.kid


def test_the_cache_follows_the_development_directory(development_home, monkeypatch, tmp_path):
    first = token_keyring()
    other = tmp_path / "other-user"
    monkeypatch.setenv("LOCALAPPDATA", str(other))
    monkeypatch.setenv("XDG_DATA_HOME", str(other))
    second = token_keyring()
    assert second is not first
    assert second.current().active.kid != first.current().active.kid
    assert (other / "watch-web" / "jwt-keys" / "keyring.json").exists()


def test_development_keyring_failure_is_raised_at_once(development_home, monkeypatch):
    """Not a lost race (here the directory is a file): no waiting for another worker"""
    monkeypatch.setattr(token_signing, "DEVELOPMENT_WAIT_SECONDS", 30.0)
    target = development_keys_directory()
    target.parent.mkdir(parents=True)
    target.write_text("not a directory", encoding="ascii")
    started = time.monotonic()
    with pytest.raises(KeyringError, match="cannot change the token keyring"):
        keys_directory(settings)
    assert time.monotonic() - started < 5


def test_development_keyring_waits_only_while_another_writer_holds_the_lock(development_home, monkeypatch):
    """A writer that holds the lock and then leaves no keyring: the waiting worker takes the free lock and creates
    the keyring itself (init_keyring waits for the lock, token_keys.WRITER_WAIT_SECONDS)"""
    monkeypatch.setattr(token_signing, "DEVELOPMENT_WAIT_SECONDS", 30.0)
    target = development_keys_directory()
    target.mkdir(parents=True)
    outcome = []

    def worker():
        try:
            keys_directory(settings)
        except KeyringError as exc:
            outcome.append(exc)

    with writer_lock(target):
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=0.5)
        assert thread.is_alive()                     # waiting for the holder of the lock
    thread.join(timeout=5)
    assert not thread.is_alive() and outcome == []
    assert (target / STATE_FILE).exists()
