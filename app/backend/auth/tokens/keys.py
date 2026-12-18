"""The Ed25519 keyring that signs and verifies the API's JWTs.

The token keys are entirely separate from the PKI: they live in a directory of their own (never `PKI_DIR`), and
this module imports nothing from `pki/`, `signer/` or `services/`. No key material, PEM text or file content ever
reaches a log line or an exception message.

Layout of the directory: `keyring.json` (the state: the active kid, the pending kid or null, and per key when it
was created and when it stopped being active), `.lock` (one writer at a time), and one file per key named by its
kind: `<kid>.key` (PKCS#8 private) for the active key and the pending one (added by the first phase of a rotation,
verify-only until it becomes active), `<kid>.pub` (SubjectPublicKeyInfo public) for every retired key. A leaked
keyring lets nobody mint tokens under a retired kid. The loader opens only the file the state's role implies and
never reads a `.key` of a retired kid.

Every write goes through a temp file and `os.replace`, and the writers order their steps so that every
intermediate state, and every state a crash leaves, loads:
- add_pending: write `<new>.key`, then the state;
- activate_pending: write `<old>.pub`, then the state, then remove `<old>.key`;
- prune: write the state, then remove the `.pub` files.
A writer waits up to WRITER_WAIT_SECONDS for the lock another writer holds (a timed rotation that meets the daily
prune), then refuses. Files the state does not name for their kind are ignored by readers and removed by the next
writer. A reader that
raced a writer (the state file changed while it read the key files) reads again.
"""
import json
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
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

PRIVATE_SUFFIX = ".key"
PUBLIC_SUFFIX = ".pub"
CLOCK_SKEW = timedelta(minutes=5)  # a stored time later than now plus this is refused
LOAD_ATTEMPTS = 3
WRITER_WAIT_SECONDS = 10.0  # how long a writer waits for the lock another writer holds (rotation against prune)

_KID = re.compile(r"[A-Za-z0-9_-]{1,64}")  # token_urlsafe output; also keeps a kid from naming a path
_TEMP_SUFFIX = ".tmp"
_FORBIDDEN_BITS = 0o027  # group may read, never write; other gets nothing
_BINARY = getattr(os, "O_BINARY", 0)  # Windows opens descriptors in text mode otherwise
_POSIX = os.name != "nt"
_LOCK_POLL_SECONDS = 0.05

_Signature = tuple[int, int, int]


class KeyringError(Exception):
    """The keyring cannot be used or changed; a one-line message for an operator, never key material"""


@dataclass(frozen=True)
class TokenKey:
    kid: str
    created_at: datetime
    retired_at: Optional[datetime]
    private_key: Optional[Ed25519PrivateKey] = field(repr=False)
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

    def private_kids(self) -> set[str]:
        return {kid for kid in self.keys if self.is_private(kid)}

    def retired_kids(self) -> set[str]:
        return {kid for kid in self.keys if not self.is_private(kid)}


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


def _lock_within(fd: int, wait_seconds: float) -> bool:
    """Try the non-blocking lock until it is taken or `wait_seconds` have passed (0: one try)"""
    deadline = time.monotonic() + wait_seconds
    while not _try_lock(fd):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_LOCK_POLL_SECONDS, remaining))
    return True


@contextmanager
def writer_lock(directory: Path, *, wait_seconds: float = 0.0) -> Iterator[None]:
    """Hold `.lock` of the keyring; KeyringError when another writer still holds it after `wait_seconds` (0: at
    once, the default: a probe must never block)"""
    try:
        fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT | _BINARY, FILE_MODE)
    except OSError as exc:
        raise KeyringError(f"cannot open the lock file of the token keyring in {directory}") from exc
    try:
        if not _lock_within(fd, wait_seconds):
            raise KeyringError("keyring is being changed")
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


@contextmanager
def _changing(directory: Path) -> Iterator[None]:
    """A writer's file system failure becomes one KeyringError line (the error name, never content)"""
    try:
        yield
    except OSError as exc:
        reason = os.strerror(exc.errno) if exc.errno is not None else type(exc).__name__
        raise KeyringError(f"cannot change the token keyring in {directory}: {reason}") from exc


# --- files ---

def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("a keyring time must be timezone-aware")
    return moment.astimezone(timezone.utc)


def _private_path(directory: Path, kid: str) -> Path:
    return directory / f"{kid}{PRIVATE_SUFFIX}"


def _public_path(directory: Path, kid: str) -> Path:
    return directory / f"{kid}{PUBLIC_SUFFIX}"


def _write_atomically(path: Path, data: bytes) -> None:
    """Write `<path>.tmp` (created FILE_MODE, never wider), then replace `path` with it"""
    temp = path.with_name(path.name + _TEMP_SUFFIX)
    try:
        temp.unlink(missing_ok=True)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, FILE_MODE)
        with os.fdopen(fd, "wb") as handle:  # a buffered write writes every byte
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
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


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


def _private_pem(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _public_pem(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def _new_kid() -> str:
    return secrets.token_urlsafe(16)


# --- the state file ---

def _time_or_none(value: Any, name: str, kid: str, now: datetime) -> Optional[datetime]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise KeyringError(f"the token keyring state has an invalid {name} for key {kid}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise KeyringError(f"the token keyring state has an invalid {name} for key {kid}") from exc
    if parsed.tzinfo is None:
        raise KeyringError(f"the token keyring state has a {name} without a time zone for key {kid}")
    parsed = parsed.astimezone(timezone.utc)
    if parsed > now + CLOCK_SKEW:
        raise KeyringError(f"the token keyring state has a {name} in the future for key {kid}")
    return parsed


def _parse_state(raw: Any, now: datetime) -> _State:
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
        created_at = _time_or_none(entry["created_at"], "created_at", kid, now)
        if created_at is None:
            raise KeyringError(f"the token keyring state has no created_at for key {kid}")
        retired_at = _time_or_none(entry["retired_at"], "retired_at", kid, now)
        if retired_at is not None and retired_at < created_at:
            raise KeyringError(f"the token keyring state has a retired_at before the created_at of key {kid}")
        keys[kid] = _Entry(created_at, retired_at)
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


def _read_state(directory: Path, now: datetime) -> _State:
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
    return _parse_state(raw, now)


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


def _state_signature(directory: Path) -> Optional[_Signature]:
    try:
        info = (directory / STATE_FILE).stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


# --- loading ---

def _check_mode(path: Path, what: str) -> None:
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise KeyringError(f"cannot stat the {what} of the token keyring ({path})") from exc
    if mode & _FORBIDDEN_BITS:
        raise KeyringError(f"the {what} of the token keyring ({path}) is writable by its group or open to "
                           f"other users: mode {mode & 0o777:o}")


def _read_key_file(path: Path, kid: str) -> bytes:
    try:
        return path.read_bytes()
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


def load_keyring(directory: Path, *, check_permissions: bool, now: Optional[datetime] = None) -> Keyring:
    """Read and check the whole keyring; KeyringError (one line, no key material) on any problem.

    `check_permissions` refuses a directory or file writable by its group or open to "other" (POSIX only: Windows
    has no such bits). `now` (default: the clock) bounds the stored times: none may be later than now plus
    CLOCK_SKEW. Read again, up to LOAD_ATTEMPTS times, when the state file changed during the read."""
    moment = _utc(now) if now is not None else datetime.now(timezone.utc)
    return _load(directory, check_permissions=check_permissions, now=moment)


def _load(directory: Path, *, check_permissions: bool, now: datetime) -> Keyring:
    attempt = 1
    while True:
        before = _state_signature(directory)
        try:
            keyring = _load_once(directory, check_permissions=check_permissions, now=now)
        except KeyringError:
            if attempt >= LOAD_ATTEMPTS or _state_signature(directory) == before:
                raise
        else:
            if attempt >= LOAD_ATTEMPTS or _state_signature(directory) == before:
                return keyring
        attempt += 1


def _load_once(directory: Path, *, check_permissions: bool, now: datetime) -> Keyring:
    if check_permissions and _POSIX:
        _check_mode(directory, "directory")
    state = _read_state(directory, now)
    if check_permissions and _POSIX:
        _check_mode(directory / STATE_FILE, "state file")
    keys: dict[str, TokenKey] = {}
    for kid, entry in state.keys.items():
        path = _private_path(directory, kid) if state.is_private(kid) else _public_path(directory, kid)
        if check_permissions and _POSIX:
            _check_mode(path, f"key file of {kid}")
        data = _read_key_file(path, kid)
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

def _tidy(directory: Path, private_kids: set[str], public_kids: set[str]) -> None:
    """Remove what a write cut short left: temp files and key files the state does not name for their kind"""
    for path in directory.iterdir():
        if path.name.endswith(_TEMP_SUFFIX):
            _remove(path)
        elif path.suffix == PRIVATE_SUFFIX and path.stem not in private_kids:
            _remove(path)
        elif path.suffix == PUBLIC_SUFFIX and path.stem not in public_kids:
            _remove(path)


def _open_for_change(directory: Path, now: datetime) -> tuple[_State, Keyring]:
    """Under the writer lock: the keyring (checked), then tidied; the state it was read from"""
    keyring = _load(directory, check_permissions=False, now=now)
    state = _read_state(directory, now)
    _tidy(directory, state.private_kids(), state.retired_kids())
    return state, keyring


def _require_directory(directory: Path) -> None:
    if not directory.is_dir():
        raise KeyringError(f"no token keyring in {directory}")


def init_keyring(directory: Path, now: datetime) -> Keyring:
    """Create the keyring with one active key; refuses when `keyring.json` exists"""
    created = _utc(now)
    with _changing(directory):
        try:
            directory.mkdir(mode=DIR_MODE, parents=True)
        except FileExistsError:
            if not directory.is_dir():
                raise
        else:
            if _POSIX:
                os.chmod(directory, DIR_MODE)  # the umask may have narrowed the mode given to mkdir()
        with writer_lock(directory, wait_seconds=WRITER_WAIT_SECONDS):
            if (directory / STATE_FILE).exists():
                raise KeyringError(f"a token keyring exists already in {directory}")
            _tidy(directory, set(), set())
            kid = _new_kid()
            _write_atomically(_private_path(directory, kid), _private_pem(Ed25519PrivateKey.generate()))
            _write_state(directory, _State(kid, None, {kid: _Entry(created, None)}))
            return _load(directory, check_permissions=False, now=created)


def add_pending(directory: Path, now: datetime) -> Keyring:
    """Rotation phase 1: add a new private key that verifies but does not sign yet; refuses when one is pending"""
    created = _utc(now)
    _require_directory(directory)
    with _changing(directory), writer_lock(directory, wait_seconds=WRITER_WAIT_SECONDS):
        state, _ = _open_for_change(directory, created)
        if state.pending is not None:
            raise KeyringError("a pending token key exists already: activate it first")
        kid = _new_kid()
        _write_atomically(_private_path(directory, kid), _private_pem(Ed25519PrivateKey.generate()))
        _write_state(directory, _State(state.active, kid, {**state.keys, kid: _Entry(created, None)}))
        return _load(directory, check_permissions=False, now=created)


def activate_pending(directory: Path, now: datetime) -> Keyring:
    """Rotation phase 2: the pending key signs; the old active key is retired, kept only as its public key"""
    retired_at = _utc(now)
    _require_directory(directory)
    with _changing(directory), writer_lock(directory, wait_seconds=WRITER_WAIT_SECONDS):
        state, keyring = _open_for_change(directory, retired_at)
        if state.pending is None:
            raise KeyringError("no pending token key to activate")
        old = state.active
        if retired_at < state.keys[old].created_at:
            raise KeyringError("the time of the activation is before the creation of the active token key")
        keys = {**state.keys, old: _Entry(state.keys[old].created_at, retired_at)}
        _write_atomically(_public_path(directory, old), _public_pem(keyring.active.public_key))
        _write_state(directory, _State(state.pending, None, keys))
        _remove(_private_path(directory, old))
        return _load(directory, check_permissions=False, now=retired_at)


def prune(directory: Path, now: datetime, retired_for: timedelta) -> list[str]:
    """Remove the retired keys retired at least `retired_for` ago; returns their kids.

    Never the active or pending key; `retired_for=timedelta(0)` removes every retired key."""
    moment = _utc(now)
    _require_directory(directory)
    with _changing(directory), writer_lock(directory, wait_seconds=WRITER_WAIT_SECONDS):
        state, _ = _open_for_change(directory, moment)
        removed = [kid for kid, entry in state.keys.items()
                   if entry.retired_at is not None and moment - entry.retired_at >= retired_for]
        if not removed:
            return []
        kept = {kid: entry for kid, entry in state.keys.items() if kid not in removed}
        _write_state(directory, _State(state.active, state.pending, kept))
        for kid in removed:
            _remove(_public_path(directory, kid))
        return removed


def rotation_overdue(keyring: Keyring, now: datetime, rotation_days: int, margin_days: int = 7) -> bool:
    """The active key is older than the rotation interval plus the margin"""
    return _utc(now) - keyring.active.created_at > timedelta(days=rotation_days + margin_days)


# --- the reload cache of an api worker ---

class KeyringCache:
    """The keyring of one process, re-read when the state file changes (a stat at most every `reload_seconds`).

    A failed re-read keeps the last good keyring, logs one warning per distinct failure (the KeyringError line, never
    key material) and sets `reload_failing` until the next good load; it is tried again at the next check. Without
    any good keyring yet, `current()` raises KeyringError, and within `reload_seconds` of a failed first load raises
    it again without touching the disk."""

    def __init__(self, directory: Path, *, check_permissions: bool, reload_seconds: float = RELOAD_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._directory = directory
        self._check_permissions = check_permissions
        self._reload_seconds = reload_seconds
        self._clock = clock
        self._keyring: Optional[Keyring] = None
        self._signature: Optional[_Signature] = None
        self._checked_at = 0.0
        self._forced_at: Optional[float] = None
        self._failed_at: Optional[float] = None
        self._failure: Optional[str] = None
        self._reload_failing = False

    @property
    def reload_failing(self) -> bool:
        """A keyring was loaded, and the last re-read of it failed: this process still signs with the kept keyring,
        but a process started now would not start (false again after the next good load)"""
        return self._reload_failing

    def current(self) -> Keyring:
        now = self._clock()
        if self._keyring is None:
            return self._first_load(now)
        if now - self._checked_at >= self._reload_seconds:
            self._checked_at = now
            signature = _state_signature(self._directory)
            if signature is None or signature != self._signature:
                return self._reload_or_keep(now, self._keyring)
        return self._keyring

    def reread_for_unknown_kid(self) -> Keyring:
        """Re-read now (a token names a kid this process does not know), at most once per `reload_seconds`"""
        now = self._clock()
        if self._keyring is None:
            return self._first_load(now)
        if self._forced_at is not None and now - self._forced_at < self._reload_seconds:
            return self._keyring
        self._forced_at = now
        return self._reload_or_keep(now, self._keyring)

    def _first_load(self, now: float) -> Keyring:
        if (self._failure is not None and self._failed_at is not None
                and now - self._failed_at < self._reload_seconds):
            raise KeyringError(self._failure)
        try:
            return self._reload(now)
        except KeyringError as exc:
            self._failed_at, self._failure = now, str(exc)
            raise

    def _reload(self, now: float) -> Keyring:
        signature = _state_signature(self._directory)
        keyring = load_keyring(self._directory, check_permissions=self._check_permissions)
        self._keyring, self._signature, self._checked_at = keyring, signature, now
        self._failed_at = self._failure = None
        self._reload_failing = False
        return keyring

    def _reload_or_keep(self, now: float, previous: Keyring) -> Keyring:
        try:
            keyring = self._reload(now)
        except KeyringError as exc:
            self._reload_failing = True
            message = str(exc)
            if message != self._failure:
                self._failure = message
                logger.warning(f"Token keyring re-read failed, keeping the last good keyring: {message}")
            return previous
        if keyring.active.kid != previous.active.kid or keyring.keys.keys() != previous.keys.keys():
            logger.info("Token keyring reloaded with changed keys")
        return keyring
