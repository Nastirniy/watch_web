"""The Ed25519 token keyring: files, state, rotation phases, reload cache"""
import errno
import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from loguru import logger

from app.backend.auth.tokens import keys as token_keys
from app.backend.auth.tokens.keys import (
    DIR_MODE,
    FILE_MODE,
    LOCK_FILE,
    STATE_FILE,
    KeyringCache,
    KeyringError,
    activate_pending,
    add_pending,
    init_keyring,
    load_keyring,
    prune,
    rotation_overdue,
    writer_lock,
)
from tests.auth.helpers import hold_writer_lock, private_key_pem, read_keyring_state, write_keyring_state

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)  # in the past: loading bounds stored times by the clock
LATER = NOW + timedelta(hours=1)


def test_init_creates_one_private_active_key(tmp_path):
    directory = tmp_path / "keys"
    keyring = init_keyring(directory, NOW)
    state = read_keyring_state(directory)
    assert state["active"] == keyring.active.kid and state["pending"] is None
    assert state["keys"] == {keyring.active.kid: {"created_at": NOW.isoformat(), "retired_at": None}}
    pem = (directory / f"{keyring.active.kid}.key").read_bytes()
    assert isinstance(serialization.load_pem_private_key(pem, password=None), Ed25519PrivateKey)
    assert sorted(p.name for p in directory.iterdir()) == sorted([LOCK_FILE, STATE_FILE, f"{keyring.active.kid}.key"])
    assert keyring.keys == {keyring.active.kid: keyring.active}
    assert keyring.pending is None and keyring.active.created_at == NOW and keyring.active.retired_at is None
    assert isinstance(keyring.active.private_key, Ed25519PrivateKey)
    assert "private_key" not in repr(keyring.active)
    assert len(keyring.active.kid) >= 16


def test_init_refuses_existing_keyring(tmp_path):
    init_keyring(tmp_path, NOW)
    with pytest.raises(KeyringError):
        init_keyring(tmp_path, NOW)


def test_add_pending_then_activate(tmp_path):
    old = init_keyring(tmp_path, NOW).active
    later = NOW + timedelta(minutes=1)
    staged = add_pending(tmp_path, later)
    assert staged.pending is not None
    new_kid = staged.pending.kid
    assert staged.active.kid == old.kid  # still signs with the old key
    assert staged.verifying_key(old.kid) is not None and staged.verifying_key(new_kid) is not None
    assert set(staged.keys) == {old.kid, new_kid}
    with pytest.raises(KeyringError):
        add_pending(tmp_path, later)

    activated = activate_pending(tmp_path, NOW + timedelta(minutes=2))
    assert activated.active.kid == new_kid and activated.pending is None
    retired = activated.keys[old.kid]
    assert retired.retired_at == NOW + timedelta(minutes=2) and retired.private_key is None
    assert not (tmp_path / f"{old.kid}.key").exists()
    pem = (tmp_path / f"{old.kid}.pub").read_bytes()
    assert isinstance(serialization.load_pem_public_key(pem), Ed25519PublicKey)
    with pytest.raises(ValueError):
        serialization.load_pem_private_key(pem, password=None)
    assert (tmp_path / f"{new_kid}.key").exists() and not (tmp_path / f"{new_kid}.pub").exists()
    with pytest.raises(KeyringError):
        activate_pending(tmp_path, NOW + timedelta(minutes=3))


def test_retired_key_still_verifies_until_pruned(tmp_path):
    old = init_keyring(tmp_path, NOW).active
    add_pending(tmp_path, NOW)
    activated = activate_pending(tmp_path, NOW)
    public = activated.verifying_key(old.kid)
    assert public is not None
    assert public.public_bytes_raw() == old.public_key.public_bytes_raw()

    assert prune(tmp_path, NOW + timedelta(days=6), retired_for=timedelta(days=7)) == []
    assert load_keyring(tmp_path, check_permissions=False).verifying_key(old.kid) is not None
    assert prune(tmp_path, NOW + timedelta(days=8), retired_for=timedelta(days=7)) == [old.kid]
    after = load_keyring(tmp_path, check_permissions=False)
    assert after.verifying_key(old.kid) is None and not (tmp_path / f"{old.kid}.pub").exists()
    assert set(read_keyring_state(tmp_path)["keys"]) == {activated.active.kid}


def test_prune_never_removes_active_or_pending(tmp_path):
    init_keyring(tmp_path, NOW)
    staged = add_pending(tmp_path, NOW)
    assert prune(tmp_path, NOW + timedelta(days=400), retired_for=timedelta(0)) == []
    kept = load_keyring(tmp_path, check_permissions=False)
    assert staged.pending is not None
    assert set(kept.keys) == {staged.active.kid, staged.pending.kid}


def test_prune_now_removes_every_retired_key(tmp_path):
    first = init_keyring(tmp_path, NOW).active
    add_pending(tmp_path, NOW)
    second = activate_pending(tmp_path, NOW + timedelta(days=1)).active
    add_pending(tmp_path, NOW + timedelta(days=2))
    third = activate_pending(tmp_path, NOW + timedelta(days=3)).active
    removed = prune(tmp_path, NOW + timedelta(days=3), retired_for=timedelta(0))
    assert sorted(removed) == sorted([first.kid, second.kid])
    left = load_keyring(tmp_path, check_permissions=False)
    assert set(left.keys) == {third.kid} and left.active.kid == third.kid
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([LOCK_FILE, STATE_FILE, f"{third.kid}.key"])


def test_load_refuses_private_retired_key(tmp_path):
    old = init_keyring(tmp_path, NOW).active
    add_pending(tmp_path, NOW)
    activate_pending(tmp_path, NOW)
    (tmp_path / f"{old.kid}.pub").write_bytes(private_key_pem())
    with pytest.raises(KeyringError, match="stored as a private key"):
        load_keyring(tmp_path, check_permissions=False)


def test_readers_ignore_and_writers_remove_files_of_another_kind(tmp_path):
    old = init_keyring(tmp_path, NOW).active
    old_key = tmp_path / f"{old.kid}.key"
    private_pem = old_key.read_bytes()
    add_pending(tmp_path, NOW)
    activated = activate_pending(tmp_path, NOW)
    old_key.write_bytes(private_pem)  # a retired kid's private file: never read
    (tmp_path / f"{activated.active.kid}.pub").write_bytes(b"junk")  # a public file of a private kid: never read
    (tmp_path / "strayKid.key").write_bytes(private_key_pem())
    (tmp_path / "strayKid.pub").write_bytes(b"junk")
    (tmp_path / f"{STATE_FILE}.tmp").write_bytes(b"{")
    loaded = load_keyring(tmp_path, check_permissions=False)
    assert loaded.keys[old.kid].private_key is None
    assert loaded.keys[old.kid].public_key.public_bytes_raw() == old.public_key.public_bytes_raw()

    add_pending(tmp_path, NOW)
    assert not old_key.exists() and not (tmp_path / f"{activated.active.kid}.pub").exists()
    assert not (tmp_path / "strayKid.key").exists() and not (tmp_path / "strayKid.pub").exists()
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize("writer", ["add_pending", "activate_pending", "prune"])
def test_every_kill_point_leaves_a_loadable_safe_keyring(tmp_path, monkeypatch, writer):
    """A writer killed after each of its file operations leaves a keyring every reader loads, and that the next
    writer tidies to exactly one file per key, of its kind"""
    write_original = token_keys._write_atomically
    remove_original = token_keys._remove
    counter = {"ops": 0, "kill_at": 0}

    def count_and_maybe_kill():
        counter["ops"] += 1
        if counter["ops"] == counter["kill_at"]:
            raise RuntimeError("killed")

    def killing_write(path, data):
        write_original(path, data)
        count_and_maybe_kill()

    def killing_remove(path):
        remove_original(path)
        count_and_maybe_kill()

    monkeypatch.setattr(token_keys, "_write_atomically", killing_write)
    monkeypatch.setattr(token_keys, "_remove", killing_remove)
    point = 1
    while True:
        directory = tmp_path / f"kill-{point}"
        counter["kill_at"] = 0
        init_keyring(directory, NOW)
        if writer != "add_pending":
            add_pending(directory, NOW)
        if writer == "prune":
            activate_pending(directory, NOW)
            add_pending(directory, NOW)
            activate_pending(directory, NOW)
        counter["ops"], counter["kill_at"] = 0, point
        try:
            if writer == "add_pending":
                add_pending(directory, LATER)
            elif writer == "activate_pending":
                activate_pending(directory, LATER)
            else:
                prune(directory, LATER, retired_for=timedelta(0))
            finished = True
        except RuntimeError:
            finished = False

        counter["kill_at"] = 0
        keyring = load_keyring(directory, check_permissions=False, now=LATER)
        signing = {keyring.active.kid} | ({keyring.pending.kid} if keyring.pending else set())
        for kid, key in keyring.keys.items():
            assert (key.private_key is not None) == (kid in signing)
        assert prune(directory, LATER, retired_for=timedelta(days=3650)) == []  # a writer: tidies
        retired = set(keyring.keys) - signing
        assert {p.stem for p in directory.glob("*.key")} == signing
        assert {p.stem for p in directory.glob("*.pub")} == retired
        assert list(directory.glob("*.tmp")) == []
        if finished:
            break
        point += 1
    assert point > 2  # every writer has at least two file operations


def test_init_cut_short_can_run_again(tmp_path, monkeypatch):
    original = token_keys._write_state

    def killed(directory, state):
        raise RuntimeError("killed")

    monkeypatch.setattr(token_keys, "_write_state", killed)
    with pytest.raises(RuntimeError):
        init_keyring(tmp_path, NOW)
    with pytest.raises(KeyringError):
        load_keyring(tmp_path, check_permissions=False)
    monkeypatch.setattr(token_keys, "_write_state", original)
    keyring = init_keyring(tmp_path, NOW)
    assert [p.name for p in tmp_path.glob("*.key")] == [f"{keyring.active.kid}.key"]


@pytest.mark.parametrize("writer", ["activate_pending", "prune"])
def test_writer_between_state_and_key_reads_does_not_fail_load(tmp_path, monkeypatch, writer):
    original = token_keys._read_state
    for attempts in (token_keys.LOAD_ATTEMPTS, 1):
        directory = tmp_path / f"attempts-{attempts}"
        init_keyring(directory, NOW)
        staged = add_pending(directory, NOW)
        if writer == "prune":
            activate_pending(directory, NOW)
            staged = add_pending(directory, NOW)
        injected = []

        def racing(path, now, directory=directory, injected=injected):
            state = original(path, now)
            if not injected:
                injected.append(True)
                if writer == "activate_pending":
                    activate_pending(directory, LATER)
                else:
                    prune(directory, LATER, retired_for=timedelta(0))
            return state

        monkeypatch.setattr(token_keys, "_read_state", racing)
        monkeypatch.setattr(token_keys, "LOAD_ATTEMPTS", attempts)
        if attempts == 1:  # without the retry the same race fails: the retry is what saves the reader
            with pytest.raises(KeyringError, match="missing"):
                load_keyring(directory, check_permissions=False, now=LATER)
            continue
        keyring = load_keyring(directory, check_permissions=False, now=LATER)
        assert injected
        assert staged.pending is not None
        if writer == "activate_pending":
            assert keyring.active.kid == staged.pending.kid
        else:
            assert set(keyring.keys) == {staged.active.kid, staged.pending.kid}


def test_load_refuses_missing_or_corrupt_file(tmp_path):
    missing = tmp_path / "missing"
    kid = init_keyring(missing, NOW).active.kid
    (missing / f"{kid}.key").unlink()
    with pytest.raises(KeyringError):
        load_keyring(missing, check_permissions=False)

    corrupt = tmp_path / "corrupt"
    kid = init_keyring(corrupt, NOW).active.kid
    armor = private_key_pem().splitlines()  # the real PEM armor lines around a body that is not a key
    junk = armor[0] + b"\nSECRETCONTENT0123456789\n" + armor[-1] + b"\n"
    (corrupt / f"{kid}.key").write_bytes(junk)
    with pytest.raises(KeyringError) as caught:
        load_keyring(corrupt, check_permissions=False)
    assert "BEGIN" not in str(caught.value) and "SECRETCONTENT" not in str(caught.value)

    unknown = tmp_path / "unknown"
    init_keyring(unknown, NOW)
    state = read_keyring_state(unknown)
    state["active"] = "not-a-listed-kid"
    write_keyring_state(unknown, state)
    with pytest.raises(KeyringError):
        load_keyring(unknown, check_permissions=False)

    traversal = tmp_path / "traversal"
    kid = init_keyring(traversal, NOW).active.kid
    state = read_keyring_state(traversal)
    state["active"] = "../outside"
    state["keys"] = {"../outside": state["keys"][kid]}
    write_keyring_state(traversal, state)
    with pytest.raises(KeyringError):
        load_keyring(traversal, check_permissions=False)

    garbled = tmp_path / "garbled"
    init_keyring(garbled, NOW)
    (garbled / STATE_FILE).write_text("{not json SECRETCONTENT", encoding="ascii")
    with pytest.raises(KeyringError) as caught:
        load_keyring(garbled, check_permissions=False)
    assert "SECRETCONTENT" not in str(caught.value)

    with pytest.raises(KeyringError):
        load_keyring(tmp_path / "nowhere", check_permissions=False)


def test_load_refuses_times_in_the_future_or_out_of_order(tmp_path):
    init_keyring(tmp_path, NOW)
    load_keyring(tmp_path, check_permissions=False, now=NOW - timedelta(minutes=4))  # inside the clock skew
    with pytest.raises(KeyringError, match="in the future"):
        load_keyring(tmp_path, check_permissions=False, now=NOW - timedelta(minutes=6))

    future = tmp_path / "future"
    init_keyring(future, datetime(2099, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(KeyringError, match="in the future"):
        load_keyring(future, check_permissions=False)  # bounded by the clock
    with pytest.raises(KeyringError, match="in the future"):
        KeyringCache(future, check_permissions=False).current()

    order = tmp_path / "order"
    old = init_keyring(order, NOW).active
    add_pending(order, NOW)
    activate_pending(order, LATER)
    state = read_keyring_state(order)
    state["keys"][old.kid]["retired_at"] = (NOW - timedelta(hours=1)).isoformat()
    write_keyring_state(order, state)
    with pytest.raises(KeyringError, match="before the created_at"):
        load_keyring(order, check_permissions=False)

    early = tmp_path / "early"
    init_keyring(early, NOW)
    add_pending(early, NOW)
    with pytest.raises(KeyringError):
        activate_pending(early, NOW - timedelta(minutes=1))
    assert read_keyring_state(early)["pending"] is not None  # nothing written


def test_writers_translate_file_system_errors(tmp_path, monkeypatch):
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="ascii")
    with pytest.raises(KeyringError, match="cannot change the token keyring"):
        init_keyring(blocker, NOW)
    with pytest.raises(KeyringError, match="cannot change the token keyring"):
        init_keyring(blocker / "below", NOW)

    init_keyring(tmp_path / "keys", NOW)

    def full(path, data):
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    monkeypatch.setattr(token_keys, "_write_atomically", full)
    with pytest.raises(KeyringError, match="cannot change the token keyring") as caught:
        add_pending(tmp_path / "keys", NOW)
    assert isinstance(caught.value.__cause__, OSError)
    assert ".key" not in str(caught.value)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_load_refuses_world_readable(tmp_path):
    directory = tmp_path / "keys"
    old = init_keyring(directory, NOW).active.kid
    add_pending(directory, NOW)
    activated = activate_pending(directory, NOW)
    assert directory.stat().st_mode & 0o777 == DIR_MODE
    written = [directory / STATE_FILE, directory / f"{old}.pub", directory / f"{activated.active.kid}.key"]
    for path in written:
        assert path.stat().st_mode & 0o777 == FILE_MODE, path
    load_keyring(directory, check_permissions=True)

    key_file = directory / f"{activated.active.kid}.key"
    for path, refused in ((key_file, 0o644), (key_file, 0o660), (directory / STATE_FILE, 0o660),
                          (directory / f"{old}.pub", 0o604)):
        path.chmod(refused)
        with pytest.raises(KeyringError):
            load_keyring(directory, check_permissions=True)
        load_keyring(directory, check_permissions=False)
        path.chmod(FILE_MODE)

    for refused in (0o755, 0o770):
        directory.chmod(refused)
        with pytest.raises(KeyringError):
            load_keyring(directory, check_permissions=True)
    directory.chmod(DIR_MODE)
    load_keyring(directory, check_permissions=True)


def test_reader_never_sees_partial_state(tmp_path, monkeypatch):
    init_keyring(tmp_path, NOW)
    replaced = []
    original = os.replace

    def spy(source, target):
        replaced.append((os.fspath(source), os.fspath(target)))
        original(source, target)

    monkeypatch.setattr(token_keys.os, "replace", spy)
    staged = add_pending(tmp_path, NOW)
    activate_pending(tmp_path, NOW)
    assert staged.pending is not None
    targets = [target for _, target in replaced]
    assert targets == [
        os.fspath(tmp_path / f"{staged.pending.kid}.key"), os.fspath(tmp_path / STATE_FILE),
        os.fspath(tmp_path / f"{staged.active.kid}.pub"), os.fspath(tmp_path / STATE_FILE),
    ]
    assert all(source.endswith(".tmp") for source, _ in replaced)
    assert list(tmp_path.glob("*.tmp")) == []


def test_second_writer_refuses_after_the_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(token_keys, "WRITER_WAIT_SECONDS", 0.2)
    init_keyring(tmp_path, NOW)
    with writer_lock(tmp_path):
        assert (tmp_path / LOCK_FILE).exists()
        with pytest.raises(KeyringError, match="keyring is being changed"):
            add_pending(tmp_path, NOW)
    assert add_pending(tmp_path, NOW).pending is not None


def test_writer_lock_waits_for_a_lock_released_within_the_window(tmp_path):
    holder = hold_writer_lock(tmp_path, release_after=0.3)
    started = time.monotonic()
    with writer_lock(tmp_path, wait_seconds=5.0):
        waited = time.monotonic() - started
    holder.join(timeout=5)
    assert 0.2 <= waited < 5.0


def test_writer_lock_refuses_after_the_window(tmp_path):
    holder = hold_writer_lock(tmp_path, release_after=1.5)
    started = time.monotonic()
    with pytest.raises(KeyringError, match="keyring is being changed"):
        with writer_lock(tmp_path, wait_seconds=0.3):
            pass
    waited = time.monotonic() - started
    holder.join(timeout=5)
    assert 0.3 <= waited < 1.5


def test_writer_lock_without_a_wait_refuses_at_once(tmp_path):
    holder = hold_writer_lock(tmp_path, release_after=1.0)
    started = time.monotonic()
    with pytest.raises(KeyringError, match="keyring is being changed"):
        with writer_lock(tmp_path):
            pass
    assert time.monotonic() - started < 0.5
    holder.join(timeout=5)


def _init(directory):
    return init_keyring(directory, NOW)


def _add(directory):
    return add_pending(directory, LATER)


def _activate(directory):
    return activate_pending(directory, LATER)


def _prune(directory):
    return prune(directory, LATER, timedelta(0))


@pytest.mark.parametrize("writer", [_init, _add, _activate, _prune], ids=["init", "add", "activate", "prune"])
def test_writers_wait_for_the_lock(tmp_path, writer):
    """A rotation that meets the daily prune (or the other way round) waits for it instead of failing"""
    assert token_keys.WRITER_WAIT_SECONDS == 10.0
    directory = tmp_path / "keys"
    if writer is not _init:
        init_keyring(directory, NOW)
        add_pending(directory, NOW)
        if writer is not _activate:
            activate_pending(directory, NOW)
    else:
        directory.mkdir()
    holder = hold_writer_lock(directory, release_after=0.3)
    writer(directory)
    holder.join(timeout=5)


def test_rotation_overdue(tmp_path):
    keyring = init_keyring(tmp_path, NOW)
    assert rotation_overdue(keyring, NOW + timedelta(days=36), rotation_days=30) is False
    assert rotation_overdue(keyring, NOW + timedelta(days=38), rotation_days=30) is True
    assert rotation_overdue(keyring, NOW + timedelta(days=38), rotation_days=30, margin_days=10) is False


def test_cache_rereads_on_change_only(tmp_path, monkeypatch):
    init_keyring(tmp_path, NOW)
    loads = []
    original = token_keys.load_keyring

    def counting(directory, *, check_permissions):
        loads.append(directory)
        return original(directory, check_permissions=check_permissions)

    monkeypatch.setattr(token_keys, "load_keyring", counting)
    ticks = [100.0]
    cache = KeyringCache(tmp_path, check_permissions=False, reload_seconds=5.0, clock=lambda: ticks[0])
    first = cache.current()
    assert len(loads) == 1

    add_pending(tmp_path, NOW)
    ticks[0] = 104.0
    assert cache.current() is first and len(loads) == 1  # inside the interval: no disk access

    ticks[0] = 105.0
    staged = cache.current()
    assert staged.pending is not None and len(loads) == 2

    ticks[0] = 111.0
    assert cache.current() is staged and len(loads) == 2  # state unchanged: a stat only, no re-read

    good_state = (tmp_path / STATE_FILE).read_text(encoding="ascii")
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        (tmp_path / STATE_FILE).write_text("{broken", encoding="ascii")
        ticks[0] = 117.0
        assert cache.current() is staged
        ticks[0] = 123.0
        assert cache.current() is staged
    finally:
        logger.remove(sink)
    assert len(messages) == 1 and "{broken" not in messages[0]

    (tmp_path / STATE_FILE).write_text(good_state, encoding="ascii")
    activate_pending(tmp_path, NOW)
    ticks[0] = 129.0
    assert cache.current().active.kid == staged.pending.kid  # a good state again: re-read


def test_cache_reports_a_failing_reread_until_the_next_good_load(tmp_path):
    """The kept keyring still serves, and the cache says that the keyring on disk can no longer be read"""
    init_keyring(tmp_path, NOW)
    ticks = [0.0]
    cache = KeyringCache(tmp_path, check_permissions=False, reload_seconds=5.0, clock=lambda: ticks[0])
    first = cache.current()
    assert cache.reload_failing is False

    good_state = (tmp_path / STATE_FILE).read_text(encoding="ascii")
    (tmp_path / STATE_FILE).write_text("{broken", encoding="ascii")
    ticks[0] = 5.0
    assert cache.current() is first
    assert cache.reload_failing is True
    ticks[0] = 7.0
    assert cache.current() is first and cache.reload_failing is True  # inside the interval: still failing

    (tmp_path / STATE_FILE).write_text(good_state, encoding="ascii")
    ticks[0] = 10.0
    cache.current()
    assert cache.reload_failing is False


def test_cache_reports_a_failing_forced_reread(tmp_path):
    init_keyring(tmp_path, NOW)
    ticks = [0.0]
    cache = KeyringCache(tmp_path, check_permissions=False, reload_seconds=5.0, clock=lambda: ticks[0])
    first = cache.current()
    (tmp_path / STATE_FILE).unlink()
    ticks[0] = 1.0
    assert cache.reread_for_unknown_kid() is first
    assert cache.reload_failing is True


def test_cache_without_any_keyring_is_not_reload_failing(tmp_path):
    """reload_failing speaks of a keyring once loaded; before any good load current() raises instead"""
    cache = KeyringCache(tmp_path / "none", check_permissions=False, reload_seconds=5.0, clock=lambda: 0.0)
    with pytest.raises(KeyringError):
        cache.current()
    assert cache.reload_failing is False


def test_reread_for_unknown_kid_is_rate_limited(tmp_path, monkeypatch):
    init_keyring(tmp_path, NOW)
    loads = []
    original = token_keys.load_keyring

    def counting(directory, *, check_permissions):
        loads.append(directory)
        return original(directory, check_permissions=check_permissions)

    monkeypatch.setattr(token_keys, "load_keyring", counting)
    ticks = [0.0]
    cache = KeyringCache(tmp_path, check_permissions=False, reload_seconds=5.0, clock=lambda: ticks[0])
    cache.current()
    loads.clear()

    staged = add_pending(tmp_path, NOW)
    assert staged.pending is not None
    ticks[0] = 1.0
    seen = cache.reread_for_unknown_kid()
    ticks[0] = 2.0
    again = cache.reread_for_unknown_kid()
    assert len(loads) == 1
    assert seen.verifying_key(staged.pending.kid) is not None and again is seen

    ticks[0] = 6.5
    cache.reread_for_unknown_kid()
    assert len(loads) == 2


def test_cache_without_a_keyring_rate_limits_the_first_load(tmp_path, monkeypatch):
    directory = tmp_path / "none"
    loads = []
    original = token_keys.load_keyring

    def counting(path, *, check_permissions):
        loads.append(path)
        return original(path, check_permissions=check_permissions)

    monkeypatch.setattr(token_keys, "load_keyring", counting)
    ticks = [0.0]
    cache = KeyringCache(directory, check_permissions=False, reload_seconds=5.0, clock=lambda: ticks[0])
    for _ in range(50):
        with pytest.raises(KeyringError, match="no token keyring"):
            cache.current()
        with pytest.raises(KeyringError, match="no token keyring"):
            cache.reread_for_unknown_kid()
    assert len(loads) == 1

    init_keyring(directory, NOW)
    ticks[0] = 4.9
    with pytest.raises(KeyringError):
        cache.current()
    ticks[0] = 5.0
    assert cache.current().active is not None and len(loads) == 2


def test_state_file_layout_matches_the_brief(tmp_path):
    init_keyring(tmp_path, NOW)
    staged = add_pending(tmp_path, NOW + timedelta(hours=1))
    state = json.loads((tmp_path / STATE_FILE).read_text(encoding="ascii"))
    assert staged.pending is not None
    assert state == {
        "active": staged.active.kid,
        "pending": staged.pending.kid,
        "keys": {
            staged.active.kid: {"created_at": NOW.isoformat(), "retired_at": None},
            staged.pending.kid: {"created_at": (NOW + timedelta(hours=1)).isoformat(), "retired_at": None},
        },
    }
