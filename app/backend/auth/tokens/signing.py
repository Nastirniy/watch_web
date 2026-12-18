"""The token keyring of this process and the keys AuthService signs and verifies with (no FastAPI here).

`token_keyring()` is the one cache of the process (auth/tokens/keys.py KeyringCache), built at its first use from
`keys_directory(settings)` and built again when `security.jwt_keys_dir`, the environment or (with the setting
empty) the development directory changes (tests point the settings at keyrings of their own). Production reads the
keyring with the permission checks; outside production an empty `jwt_keys_dir` means a development keyring in a
per-user directory outside the repository, created when missing.

Requests verify on the event loop, but nothing here relies on it: the cache is built under a lock and every read
of it takes one lock, so a caller in FastAPI's threadpool cannot interleave with another (the reads are a
dict lookup and, at most every RELOAD_SECONDS, a stat).

Log lines name at most a single kid (public in every token header), never a kid list, key ages or key material.
"""
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from loguru import logger

from app.backend.auth.tokens.keys import (
    RELOAD_SECONDS,
    STATE_FILE,
    Keyring,
    KeyringCache,
    KeyringError,
    init_keyring,
    writer_lock,
)
from app.backend.config import Settings, settings
from app.backend.enums.general import AppEnvironment

ALGORITHM = "EdDSA"  # RFC 8037, curve Ed25519: the only algorithm a token is signed or read with
# The re-read interval and the clock of the process cache, read when it is built (tests set them)
KEYRING_RELOAD_SECONDS = RELOAD_SECONDS
KEYRING_CLOCK: Callable[[], float] = time.monotonic
DEVELOPMENT_WAIT_SECONDS = 10.0  # how long a worker waits for the development keyring another worker is creating
_DEVELOPMENT_POLL_SECONDS = 0.1


def is_production(config: Settings) -> bool:
    return config.app.environment == AppEnvironment.PRODUCTION.value


def development_keys_directory() -> Path:
    """The per-user directory of the development keyring: the user's local data directory, never the repository"""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "watch-web" / "jwt-keys"


def keys_directory(config: Settings) -> Path:
    """The directory of the token keyring.

    Production: `security.jwt_keys_dir`, required (KeyringError when empty). Outside production an empty
    `jwt_keys_dir` is the development directory, where a keyring is created (one log line) when there is none."""
    configured = config.security.jwt_keys_dir.strip()
    if configured:
        return Path(configured)
    if is_production(config):
        raise KeyringError("security.jwt_keys_dir is not set: production needs a token keyring "
                           "(MYSETTINGS_SECURITY__JWT_KEYS_DIR)")
    directory = development_keys_directory()
    _ensure_development_keyring(directory)
    return directory


def _ensure_development_keyring(directory: Path) -> None:
    """Create the development keyring when missing. Several workers may start at once: init_keyring waits for the
    writer lock (token_keys.WRITER_WAIT_SECONDS) and refuses when the keyring exists by then or the lock stays held,
    so a worker that lost that race waits for the winner's state file (written last), and only while the lock is held. A file system failure
    (permission denied, a lock file that cannot be opened: a KeyringError raised from an OSError) is raised at once."""
    if (directory / STATE_FILE).exists():
        return
    try:
        init_keyring(directory, datetime.now(timezone.utc))
    except KeyringError as failure:
        if failure.__cause__ is not None:
            raise
        deadline = time.monotonic() + DEVELOPMENT_WAIT_SECONDS
        while not (directory / STATE_FILE).exists():
            if not _writer_busy(directory) and not (directory / STATE_FILE).exists():
                raise   # no writer and still no keyring: not a race this worker lost
            if time.monotonic() >= deadline:
                raise
            time.sleep(_DEVELOPMENT_POLL_SECONDS)
        return
    logger.info(f"Created a development token keyring in {directory}")


def _writer_busy(directory: Path) -> bool:
    """Another process or thread holds the writer lock of the keyring (one try: a probe never waits for the lock)"""
    try:
        with writer_lock(directory):
            return False
    except KeyringError as busy:
        if busy.__cause__ is not None:   # the lock file cannot be opened: a failure, not a writer
            raise
        return True


class _LockedKeyringCache(KeyringCache):
    """KeyringCache whose reads take one lock: callers in several threads never interleave inside it. The lock is
    not reentrant: KeyringCache.current() and reread_for_unknown_kid() must never call each other (they share only
    private helpers)."""

    def __init__(self, directory: Path, *, check_permissions: bool, reload_seconds: float = RELOAD_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(directory, check_permissions=check_permissions, reload_seconds=reload_seconds, clock=clock)
        self._lock = threading.Lock()

    def current(self) -> Keyring:
        with self._lock:
            return super().current()

    def reread_for_unknown_kid(self) -> Keyring:
        with self._lock:
            return super().reread_for_unknown_kid()


_build_lock = threading.Lock()
_cache: Optional[KeyringCache] = None
_cache_for: Optional[tuple[str, bool, str]] = None


def token_keyring() -> KeyringCache:
    """The keyring cache of this process (built at the first use; again when the keys directory setting, the
    environment or the development directory changed). KeyringError when production has no `jwt_keys_dir` or the
    development keyring cannot be created; a keyring that cannot be read raises from the cache's `current()`."""
    global _cache, _cache_for
    configured = settings.security.jwt_keys_dir
    # with jwt_keys_dir empty the directory follows LOCALAPPDATA / XDG_DATA_HOME (a path computation, no disk access)
    development = "" if configured.strip() else str(development_keys_directory())
    wanted = (configured, is_production(settings), development)
    with _build_lock:
        if _cache is None or _cache_for != wanted:
            _cache = _LockedKeyringCache(keys_directory(settings), check_permissions=is_production(settings),
                                         reload_seconds=KEYRING_RELOAD_SECONDS, clock=KEYRING_CLOCK)
            _cache_for = wanted
        return _cache


def signing_key() -> tuple[str, Ed25519PrivateKey]:
    """The kid and private key of the active key"""
    active = token_keyring().current().active
    if active.private_key is None:  # the loader keeps the private key of the active key; never reached
        raise KeyringError(f"the active token key {active.kid} has no private key")
    return active.kid, active.private_key


def verifying_key(kid: str) -> Optional[Ed25519PublicKey]:
    """The public key of `kid`; for a kid this process does not know, the keyring is read once more (at most once
    per reload interval: a rotation another process just made) before the answer is None"""
    cache = token_keyring()
    key = cache.current().verifying_key(kid)
    if key is None:
        key = cache.reread_for_unknown_kid().verifying_key(kid)
    return key
