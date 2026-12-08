"""The operator's tool for the token keyring (the Ed25519 keys that sign the API's JWTs, DEPLOYMENT.md).

    python -m app.backend.cli.jwt_keys init [--dir DIR]
        creates the keyring with one active key; refuses when one exists
    python -m app.backend.cli.jwt_keys rotate [--dir DIR] [--wait-seconds N]
        adds a pending key, waits N seconds (default 3 * RELOAD_SECONDS) so every api worker has read it, then makes
        it the active one; prints the new kid only
    python -m app.backend.cli.jwt_keys prune [--dir DIR] [--retired-days D | --now]
        removes the retired keys retired at least D days ago (default 7); prints the removed count
    python -m app.backend.cli.jwt_keys status [--dir DIR]
        active=, pending= and one key= line per key (kid, created, retired), would_prune= (key=value lines)
    python -m app.backend.cli.jwt_keys check [--dir DIR] [--if-configured]
        loads the keyring with the permission checks; exit 0 when the api can use it

DIR is `--dir`, else the environment variable JWT_KEYS_DIR, else MYSETTINGS_SECURITY__JWT_KEYS_DIR (the setting the
api reads). With `check --if-configured` and no directory, nothing is checked (development images, tests).
The api image runs `check --if-configured` before uvicorn. Exit 0 ok, 2 refused: one line `jwt_keys: <message>` on
stderr, never key material. The tool builds no Settings (the tool service has no database settings) and imports only
auth/token_keys. init, rotate and prune change files and must run as the keyring's owner, never as root.
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.backend.auth import token_keys
from app.backend.auth.token_keys import RELOAD_SECONDS, KeyringError

ENV_DIRECTORIES = ("JWT_KEYS_DIR", "MYSETTINGS_SECURITY__JWT_KEYS_DIR")
DEFAULT_WAIT_SECONDS = 3 * RELOAD_SECONDS
DEFAULT_RETIRED_DAYS = 7  # far above the longest token lifetime; a retired key is public only, keeping it costs nothing
REFUSED = 2


def _effective_uid() -> Optional[int]:
    """The user id the tool runs as; None where the platform has none (Windows)"""
    return os.geteuid() if hasattr(os, "geteuid") else None


def _directory(option: Optional[str]) -> Optional[Path]:
    if option:
        return Path(option)
    for name in ENV_DIRECTORIES:
        value = os.environ.get(name)
        if value:
            return Path(value)
    return None


def _required_directory(option: Optional[str]) -> Path:
    directory = _directory(option)
    if directory is None:
        raise KeyringError("no keyring directory: give --dir or set JWT_KEYS_DIR")
    return directory


def _refuse_root() -> None:
    if _effective_uid() == 0:
        raise KeyringError("this command changes the keyring: run it as the keyring's owner (the jwt-keys tool "
                           "service user), not as root")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.backend.cli.jwt_keys", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    directory_help = "the keyring directory (default: env JWT_KEYS_DIR, then MYSETTINGS_SECURITY__JWT_KEYS_DIR)"

    init = commands.add_parser("init", help="create the keyring with one active key")
    init.add_argument("--dir", help=directory_help)

    rotate = commands.add_parser("rotate", help="add a pending key, wait, make it the active one; prints its kid")
    rotate.add_argument("--dir", help=directory_help)
    rotate.add_argument("--wait-seconds", type=float, default=DEFAULT_WAIT_SECONDS,
                        help=f"seconds between adding the new key and activating it (default {DEFAULT_WAIT_SECONDS:g}, "
                             f"3 * the api's reload interval of {RELOAD_SECONDS:g} s): it must exceed that interval, "
                             "or a worker that has not read the new key yet rejects the tokens signed with it")

    prune = commands.add_parser("prune", help="remove retired keys; prints how many")
    prune.add_argument("--dir", help=directory_help)
    ages = prune.add_mutually_exclusive_group()
    ages.add_argument("--retired-days", type=int, default=DEFAULT_RETIRED_DAYS,
                      help=f"remove keys retired at least this many days ago (default {DEFAULT_RETIRED_DAYS}; keep it "
                           "above the longest token lifetime)")
    ages.add_argument("--now", action="store_true",
                      help="remove every retired key now: tokens signed with the removed keys stop verifying at once")

    status = commands.add_parser("status", help="active and pending kid, every key, what prune would remove")
    status.add_argument("--dir", help=directory_help)

    check = commands.add_parser("check", help="exit 0 when the api can use the keyring, 2 when it cannot")
    check.add_argument("--dir", help=directory_help)
    check.add_argument("--if-configured", action="store_true",
                       help="exit 0 silently when no directory is given or set")
    return parser


def _stamp(moment: Optional[datetime]) -> str:
    return moment.isoformat() if moment is not None else ""


def _status(directory: Path) -> None:
    now = _now()
    keyring = token_keys.load_keyring(directory, check_permissions=False)
    print(f"active={keyring.active.kid}")
    print(f"pending={keyring.pending.kid if keyring.pending is not None else ''}")
    for kid, key in sorted(keyring.keys.items(), key=lambda item: item[1].created_at):
        print(f"key={kid} created={_stamp(key.created_at)} retired={_stamp(key.retired_at)}")
    horizon = timedelta(days=DEFAULT_RETIRED_DAYS)
    removable = [kid for kid, key in keyring.keys.items()
                 if key.retired_at is not None and now - key.retired_at >= horizon]
    print(f"would_prune={','.join(sorted(removable))}")


def run(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    command: str = args.command
    if command == "check" and args.if_configured and _directory(args.dir) is None:
        return 0
    if command in ("init", "rotate", "prune"):
        _refuse_root()
    directory = _required_directory(args.dir)
    if command == "init":
        token_keys.init_keyring(directory, _now())
    elif command == "rotate":
        pending = token_keys.add_pending(directory, _now()).pending
        if pending is None:
            raise RuntimeError("unreachable: add_pending leaves a pending key")
        time.sleep(max(args.wait_seconds, 0.0))
        token_keys.activate_pending(directory, _now())
        print(pending.kid)
    elif command == "prune":
        age = timedelta(0) if args.now else timedelta(days=args.retired_days)
        print(len(token_keys.prune(directory, _now(), age)))
    elif command == "status":
        _status(directory)
    else:
        token_keys.load_keyring(directory, check_permissions=True)
    return 0


def main(argv: list[str]) -> int:
    try:
        return run(argv)
    except KeyringError as exc:
        print(f"jwt_keys: {exc}", file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
