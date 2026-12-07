"""The Ed25519 keyring that signs and verifies the API's JWTs.

The token keys are entirely separate from the PKI: they live in a directory of their own (never `PKI_DIR`), and
this module imports nothing from `pki/`, `signer/` or `services/`. No key material, PEM text or file content ever
reaches a log line or an exception message.

Layout of the directory: `keyring.json` (the state: the active kid, the pending kid or null, and per key when it
was created and when it stopped being active), one `<kid>.pem` per key, and `.lock` (one writer at a time).
Only the active key and the pending one (added by the first phase of a rotation, verify-only until it becomes
active) are stored as private keys (PKCS#8); every retired key is stored as its public key (SubjectPublicKeyInfo),
so a leaked keyring lets nobody mint tokens under a retired kid. Loading refuses any other combination.

Every write goes through a temp file and `os.replace`, so a reader never sees a half-written file. A change of
the active key writes the state first and then rewrites the old key's file as public; a writer that finds a
retired key still stored as private (a write cut short in between) finishes that rewrite before its own change.
"""
import json
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterator, Mapping, Optional

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from loguru import logger

STATE_FILE = "keyring.json"
LOCK_FILE = ".lock"
RELOAD_SECONDS = 5.0
FILE_MODE = 0o640
DIR_MODE = 0o750

_KID = re.compile(r"[A-Za-z0-9_-]{1,64}")  # token_urlsafe output; also keeps a kid from naming a path
_TEMP_SUFFIX = ".tmp"
_KEY_SUFFIX = ".pem"
_OTHER_BITS = 0o007
_BINARY = getattr(os, "O_BINARY", 0)  # Windows opens descriptors in text mode otherwise
_POSIX = os.name != "nt"


class KeyringError(Exception):
    """The keyring cannot be used or changed; a one-line message for an operator, never key material"""


@dataclass(frozen=True)
class TokenKey:
    kid: str
    created_at: datetime
    retired_at: Optional[datetime]
    private_key: Optional[Ed25519PrivateKey]
    public_key: Ed25519PublicKey


@dataclass(frozen=True)
class Keyring:
    active: TokenKey
    pending: Optional[TokenKey]
    keys: Mapping[str, TokenKey]  # every verifiable key, the active and pending ones included

    def verifying_key(self, kid: str) -> Optional[Ed25519PublicKey]:
        key = self.keys.get(kid)
        return key.public_key if key is not None else None


@dataclass(frozen=True)
class _Entry:
    created_at: datetime
    retired_at: Optional[datetime]


@dataclass(frozen=True)
class _State:
    active: str
    pending: Optional[str]
    keys: dict[str, _Entry]

    def is_private(self, kid: str) -> bool:
        return kid == self.active or kid == self.pending


# --- the writer lock (the platform split of services/backups/locking.py; auth never imports services) ---

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def writer_lock(directory: Path) -> Iterator[None]:
    """Hold `.lock` of the keyring; KeyringError at once when another writer holds it"""
    try:
        fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT | _BINARY, FILE_MODE)
    except OSError as exc:
        raise KeyringError(f"cannot open the lock file of the token keyring in {directory}") from exc
    try:
        if not _try_lock(fd):
            raise KeyringError("keyring is being changed")
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


# --- files ---

def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("a keyring time must be timezone-aware")
    return moment.astimezone(timezone.utc)


def _key_path(directory: Path, kid: str) -> Path:
    return directory / f"{kid}{_KEY_SUFFIX}"


def _write_atomically(path: Path, data: bytes) -> None:
    """Write `<path>.tmp` (created FILE_MODE, never wider), then replace `path` with it"""
    temp = path.with_name(path.name + _TEMP_SUFFIX)
    try:
        temp.unlink(missing_ok=True)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, FILE_MODE)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        if _POSIX:
            os.chmod(temp, FILE_MODE)  # the umask may have narrowed the mode given to open()
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    if _POSIX:
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def _private_pem(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _public_pem(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def _new_kid() -> str:
    return secrets.token_urlsafe(16)


# --- the state file ---

def _time_or_none(value: Any, field: str, kid: str) -> Optional[datetime]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise KeyringError(f"the token keyring state has an invalid {field} for key {kid}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise KeyringError(f"the token keyring state has an invalid {field} for key {kid}") from exc
    if parsed.tzinfo is None:
        raise KeyringError(f"the token keyring state has a {field} without a time zone for key {kid}")
    return parsed.astimezone(timezone.utc)


def _parse_state(raw: Any) -> _State:
    if not isinstance(raw, dict) or set(raw) != {"active", "pending", "keys"}:
        raise KeyringError("the token keyring state does not have the fields active, pending and keys")
    keys_raw = raw["keys"]
    if not isinstance(keys_raw, dict):
        raise KeyringError("the token keyring state has no key list")
    keys: dict[str, _Entry] = {}
    for kid, entry in keys_raw.items():
        if not isinstance(kid, str) or not _KID.fullmatch(kid):
            raise KeyringError("the token keyring state names a key with an invalid kid")
        if not isinstance(entry, dict) or set(entry) != {"created_at", "retired_at"}:
            raise KeyringError(f"the token keyring state has an invalid entry for key {kid}")
        created_at = _time_or_none(entry["created_at"], "created_at", kid)
        if created_at is None:
            raise KeyringError(f"the token keyring state has no created_at for key {kid}")
        keys[kid] = _Entry(created_at, _time_or_none(entry["retired_at"], "retired_at", kid))
    active, pending = raw["active"], raw["pending"]
    if not isinstance(active, str) or active not in keys:
        raise KeyringError("the token keyring state names an active key it does not list")
    if pending is not None and (not isinstance(pending, str) or pending not in keys or pending == active):
        raise KeyringError("the token keyring state names a pending key it does not list")
    state = _State(active, pending, keys)
    for kid, entry in keys.items():
        if state.is_private(kid) and entry.retired_at is not None:
            raise KeyringError(f"the token keyring state marks the active or pending key {kid} as retired")
        if not state.is_private(kid) and entry.retired_at is None:
            raise KeyringError(f"the token keyring state lists key {kid} as neither active, pending nor retired")
    return state


def _read_state(directory: Path) -> _State:
    path = directory / STATE_FILE
    try:
        data = path.read_bytes()
    except FileNotFoundError as exc:
        raise KeyringError(f"no token keyring in {directory}") from exc
    except OSError as exc:
        raise KeyringError(f"cannot read the token keyring state in {directory}") from exc
    try:
        raw = json.loads(data.decode("ascii"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise KeyringError(f"the token keyring state in {directory} is not valid JSON") from exc
    return _parse_state(raw)


def _write_state(directory: Path, state: _State) -> None:
    raw = {
        "active": state.active,
        "pending": state.pending,
        "keys": {
            kid: {
                "created_at": entry.created_at.isoformat(),
                "retired_at": entry.retired_at.isoformat() if entry.retired_at is not None else None,
            }
            for kid, entry in state.keys.items()
        },
    }
    _write_atomically(directory / STATE_FILE, (json.dumps(raw, indent=2) + "\n").encode("ascii"))


# --- loading ---

def _check_mode(path: Path, what: str) -> None:
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise KeyringError(f"cannot stat the {what} of the token keyring") from exc
    if mode & _OTHER_BITS:
        raise KeyringError(f"the {what} of the token keyring ({path}) is open to other users: "
                           f"mode {mode & 0o777:o}")


def _read_key_file(directory: Path, kid: str) -> bytes:
    try:
        return _key_path(directory, kid).read_bytes()
    except FileNotFoundError as exc:
        raise KeyringError(f"the key file of token key {kid} is missing") from exc
    except OSError as exc:
        raise KeyringError(f"cannot read the key file of token key {kid}") from exc


def _load_private(data: bytes, kid: str) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise KeyringError(f"the key file of token key {kid} is not a private Ed25519 key") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise KeyringError(f"the key file of token key {kid} is not a private Ed25519 key")
    return key


def _load_public(data: bytes, kid: str) -> Ed25519PublicKey:
    try:
        key = serialization.load_pem_public_key(data)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        if _holds_private_key(data):
            raise KeyringError(f"retired token key {kid} is stored as a private key") from exc
        raise KeyringError(f"the key file of token key {kid} is not a public Ed25519 key") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise KeyringError(f"the key file of token key {kid} is not a public Ed25519 key")
    return key


def _holds_private_key(data: bytes) -> bool:
    try:
        serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return False
    return True


def load_keyring(directory: Path, *, check_permissions: bool) -> Keyring:
    """Read and check the whole keyring; KeyringError (one line, no key material) on any problem.

    `check_permissions` refuses a directory or file open to "other" (POSIX only: Windows has no such bits)."""
    return _load(directory, check_permissions=check_permissions)


def _load(directory: Path, *, check_permissions: bool) -> Keyring:
    if check_permissions and _POSIX:
        _check_mode(directory, "directory")
    state = _read_state(directory)
    if check_permissions and _POSIX:
        _check_mode(directory / STATE_FILE, "state file")
    keys: dict[str, TokenKey] = {}
    for kid, entry in state.keys.items():
        if check_permissions and _POSIX:
            _check_mode(_key_path(directory, kid), f"key file of {kid}")
        data = _read_key_file(directory, kid)
        if state.is_private(kid):
            signing_key = _load_private(data, kid)
            private_key: Optional[Ed25519PrivateKey] = signing_key
            public_key = signing_key.public_key()
        else:
            private_key = None
            public_key = _load_public(data, kid)
        keys[kid] = TokenKey(kid, entry.created_at, entry.retired_at, private_key, public_key)
    pending = keys[state.pending] if state.pending is not None else None
    return Keyring(active=keys[state.active], pending=pending, keys=MappingProxyType(keys))


# --- writers ---

def _tidy(directory: Path, state: _State) -> None:
    """Finish a write cut short: a retired key still private becomes public, files the state does not name go"""
    for kid, entry in state.keys.items():
        if entry.retired_at is None:
            continue
        data = _read_key_file(directory, kid)
        if _holds_private_key(data):
            _write_atomically(_key_path(directory, kid), _public_pem(_load_private(data, kid).public_key()))
    for path in directory.iterdir():
        stray_key = path.suffix == _KEY_SUFFIX and path.stem not in state.keys
        if stray_key or path.name.endswith(_TEMP_SUFFIX):
            path.unlink(missing_ok=True)


def _open_for_change(directory: Path) -> tuple[_State, Keyring]:
    """Under the writer lock: the state, tidied, and the keyring it describes (checked)"""
    state = _read_state(directory)
    _tidy(directory, state)
    return state, _load(directory, check_permissions=False)


def _require_directory(directory: Path) -> None:
    if not directory.is_dir():
        raise KeyringError(f"no token keyring in {directory}")


def init_keyring(directory: Path, now: datetime) -> Keyring:
    """Create the keyring with one active key; refuses when `keyring.json` exists"""
    created = _utc(now)
    if not directory.exists():
        directory.mkdir(mode=DIR_MODE, parents=True)
        if _POSIX:
            os.chmod(directory, DIR_MODE)  # the umask may have narrowed the mode given to mkdir()
    with writer_lock(directory):
        if (directory / STATE_FILE).exists():
            raise KeyringError(f"a token keyring exists already in {directory}")
        kid = _new_kid()
        _write_atomically(_key_path(directory, kid), _private_pem(Ed25519PrivateKey.generate()))
        _write_state(directory, _State(kid, None, {kid: _Entry(created, None)}))
        return _load(directory, check_permissions=False)


def add_pending(directory: Path, now: datetime) -> Keyring:
    """Rotation phase 1: add a new private key that verifies but does not sign yet; refuses when one is pending"""
    created = _utc(now)
    _require_directory(directory)
    with writer_lock(directory):
        state, _ = _open_for_change(directory)
        if state.pending is not None:
            raise KeyringError("a pending token key exists already: activate it first")
        kid = _new_kid()
        _write_atomically(_key_path(directory, kid), _private_pem(Ed25519PrivateKey.generate()))
        _write_state(directory, _State(state.active, kid, {**state.keys, kid: _Entry(created, None)}))
        return _load(directory, check_permissions=False)


def activate_pending(directory: Path, now: datetime) -> Keyring:
    """Rotation phase 2: the pending key signs; the old active key is retired and its file rewritten as public"""
    retired_at = _utc(now)
    _require_directory(directory)
    with writer_lock(directory):
        state, keyring = _open_for_change(directory)
        if state.pending is None:
            raise KeyringError("no pending token key to activate")
        old = state.active
        keys = {**state.keys, old: _Entry(state.keys[old].created_at, retired_at)}
        _write_state(directory, _State(state.pending, None, keys))
        _write_atomically(_key_path(directory, old), _public_pem(keyring.active.public_key))
        return _load(directory, check_permissions=False)


def prune(directory: Path, now: datetime, retired_for: timedelta) -> list[str]:
    """Remove the retired keys retired at least `retired_for` ago; returns their kids.

    Never the active or pending key; `retired_for=timedelta(0)` removes every retired key."""
    moment = _utc(now)
    _require_directory(directory)
    with writer_lock(directory):
        state, _ = _open_for_change(directory)
        removed = [kid for kid, entry in state.keys.items()
                   if entry.retired_at is not None and moment - entry.retired_at >= retired_for]
        if not removed:
            return []
        kept = {kid: entry for kid, entry in state.keys.items() if kid not in removed}
        _write_state(directory, _State(state.active, state.pending, kept))
        for kid in removed:
            _key_path(directory, kid).unlink(missing_ok=True)
        return removed


def rotation_overdue(keyring: Keyring, now: datetime, rotation_days: int, margin_days: int = 7) -> bool:
    """The active key is older than the rotation interval plus the margin"""
    return _utc(now) - keyring.active.created_at > timedelta(days=rotation_days + margin_days)


# --- the reload cache of an api worker ---

class KeyringCache:
    """The keyring of one process, re-read when the state file changes (a stat at most every `reload_seconds`).

    A failed re-read keeps the last good keyring and logs once per distinct failure; it is tried again at the next
    check. Without any good keyring yet, `current()` raises KeyringError."""

    def __init__(self, directory: Path, *, check_permissions: bool, reload_seconds: float = RELOAD_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._directory = directory
        self._check_permissions = check_permissions
        self._reload_seconds = reload_seconds
        self._clock = clock
        self._keyring: Optional[Keyring] = None
        self._signature: Optional[tuple[int, int, int]] = None
        self._checked_at = 0.0
        self._forced_at: Optional[float] = None
        self._failure: Optional[str] = None

    def current(self) -> Keyring:
        now = self._clock()
        if self._keyring is None:
            return self._reload(now)
        if now - self._checked_at >= self._reload_seconds:
            self._checked_at = now
            signature = self._stat()
            if signature is None or signature != self._signature:
                return self._reload_or_keep(now, self._keyring)
        return self._keyring

    def reread_for_unknown_kid(self) -> Keyring:
        """Re-read now (a token names a kid this process does not know), at most once per `reload_seconds`"""
        now = self._clock()
        if self._keyring is None:
            self._forced_at = now
            return self._reload(now)
        if self._forced_at is not None and now - self._forced_at < self._reload_seconds:
            return self._keyring
        self._forced_at = now
        return self._reload_or_keep(now, self._keyring)

    def _stat(self) -> Optional[tuple[int, int, int]]:
        try:
            info = (self._directory / STATE_FILE).stat()
        except OSError:
            return None
        return info.st_mtime_ns, info.st_size, info.st_ino

    def _reload(self, now: float) -> Keyring:
        signature = self._stat()
        keyring = load_keyring(self._directory, check_permissions=self._check_permissions)
        self._keyring, self._signature, self._checked_at, self._failure = keyring, signature, now, None
        return keyring

    def _reload_or_keep(self, now: float, previous: Keyring) -> Keyring:
        try:
            keyring = self._reload(now)
        except KeyringError as exc:
            message = str(exc)
            if message != self._failure:
                self._failure = message
                logger.warning(f"Token keyring re-read failed, keeping the last good keyring: {message}")
            return previous
        if keyring.active.kid != previous.active.kid or keyring.keys.keys() != previous.keys.keys():
            logger.info("Token keyring reloaded with changed keys")
        return keyring
