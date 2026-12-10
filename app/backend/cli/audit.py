"""The audit log's tool: the only way audit rows are removed (DEPLOYMENT.md "Audit retention").

    python -m app.backend.cli.audit retention [--dry-run]
    python -m app.backend.cli.audit purge --category <name> --older-than-days <n> [--dry-run]
    python -m app.backend.cli.audit list [--json]
    python -m app.backend.cli.audit verify <archive>

Run in the audit-purge tool service (docker-compose.audit.yml: a user of its own, the archive directory mounted only
there), never in the api container: docker compose run --rm audit-purge retention.

retention: every category with a retention_days (PATCH /audit-logs/settings) loses its rows older than that; the
daily timer runs it. purge: the rows of one category older than a number of days, by hand. Both write the rows to an
archive folder first and record the removal in an audit.purge row (services/audit/retention.py); both refuse an age
below audit.min_purge_age_days. --dry-run prints the counts and changes nothing. list / verify read the archive
folders (verify: the file is the one its manifest describes).

retention and purge (--dry-run too) run only on the schema of their own release (bootstrap/schema_range.py, role
audit-purge: R = H): the archive holds the columns this code knows, so on a schema a newer release migrated (after a
rollback by tag) nothing is removed; one SCHEMA CHECK FAILED (audit-purge) line and exit 3.

Exit codes: 0 done, 1 failed (verify: mismatch), 2 usage (the archive directory is not set), 3 refused (too recent,
another purge running, run as root, the schema is not this release's).
"""
import argparse
import asyncio
import dataclasses
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from sqlalchemy.ext.asyncio import AsyncEngine

from app.backend.bootstrap.schema_range import SchemaOutOfRange, check_schema
from app.backend.config import settings
from app.backend.database import close_db, get_engine
from app.backend.enums.audit import AuditCategory
from app.backend.errors.coded import CodedError
from app.backend.services.audit.archive import list_archives, verify_archive
from app.backend.services.audit.retention import PurgeRefused, PurgeResult, purge, run_retention

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_root() -> bool:
    geteuid = getattr(os, "geteuid", None)      # no such call on Windows
    return geteuid is not None and geteuid() == 0


def _error(line: str) -> None:
    print(line, file=sys.stderr)


def _may_write(dry_run: bool) -> Optional[int]:
    """The exit code that refuses a run that would write, None when it may: the archive directory must be set, and
    never as root (the files would belong to root; the service has a user of its own)"""
    if dry_run:
        return None
    if not settings.audit.archive_dir:
        _error("the audit archive directory is not configured (MYSETTINGS_AUDIT__ARCHIVE_DIR)")
        return EXIT_USAGE
    if _is_root():
        _error("refused: never purge as root (run the audit-purge service, a user of its own)")
        return EXIT_REFUSED
    return None


def _purged(result: PurgeResult) -> str:
    if result.dry_run:
        line = f"would remove {result.count} row(s) older than {result.cutoff.isoformat()}"
    elif result.count == 0:
        line = f"removed 0 row(s) older than {result.cutoff.isoformat()}"
    else:
        line = (f"removed {result.count} row(s), ids {result.min_id} to {result.max_id}, "
                f"archive {result.archive_name} sha256 {result.archive_sha256}")
    return line + (f"; {result.remaining} more left (run again)" if result.remaining else "")


async def _schema_is_ours(engine: AsyncEngine) -> bool:
    """The database is at the head of this release; else the one line is printed and nothing may be removed"""
    try:
        await check_schema("audit-purge", engine)
    except SchemaOutOfRange as refused:
        _error(str(refused))
        return False
    return True


async def cmd_purge(args: argparse.Namespace) -> int:
    refused = _may_write(args.dry_run)
    if refused is not None:
        return refused
    engine = await get_engine()
    if not await _schema_is_ours(engine):
        return EXIT_REFUSED
    category = AuditCategory(args.category)
    result = await purge(engine, settings.audit, category, args.older_than_days, dry_run=args.dry_run, now=_now())
    print(f"{category.value}: {_purged(result)}")
    return EXIT_OK


async def cmd_retention(args: argparse.Namespace) -> int:
    refused = _may_write(args.dry_run)
    if refused is not None:
        return refused
    engine = await get_engine()
    if not await _schema_is_ours(engine):
        return EXIT_REFUSED
    outcomes = await run_retention(engine, settings.audit, dry_run=args.dry_run, now=_now())
    code = EXIT_OK
    for outcome in outcomes:
        name = outcome.category.value
        if outcome.refused is not None:
            _error(f"{name}: refused ({outcome.refused}: retention_days {outcome.retention_days} is below the "
                   f"minimum {settings.audit.min_purge_age_days})")
            code = EXIT_REFUSED
            continue
        verb = "would remove" if args.dry_run else "removed"
        archives = f", archive(s) {', '.join(outcome.archive_names)}" if outcome.archive_names else ""
        print(f"{name}: {verb} {outcome.count} row(s) older than {outcome.retention_days} day(s){archives}")
    if not outcomes:
        print("no category has a retention")
    return code


async def cmd_list(args: argparse.Namespace) -> int:
    manifests = list_archives(settings.audit.archive_dir) if settings.audit.archive_dir else []
    if args.json:
        print(json.dumps([dataclasses.asdict(manifest) for manifest in manifests], indent=2))
        return EXIT_OK
    for manifest in manifests:
        print(f"{manifest.name}  {manifest.category}  {manifest.row_count} row(s)  ids {manifest.min_id} to "
              f"{manifest.max_id}  older than {manifest.cutoff}  sha256 {manifest.sha256}")
    if not manifests:
        print("no archives")
    return EXIT_OK


async def cmd_verify(args: argparse.Namespace) -> int:
    name = Path(args.archive).name      # a folder of the archive directory, never a path out of it
    if not settings.audit.archive_dir or name != args.archive:
        _error(f"{args.archive}: no such archive")
        return EXIT_FAILED
    ok = verify_archive(Path(settings.audit.archive_dir) / name)
    print(f"{name}: {'ok' if ok else 'mismatch'}")
    return EXIT_OK if ok else EXIT_FAILED


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="audit", description="Audit log retention and archives (DEPLOYMENT.md)")
    commands = parser.add_subparsers(dest="command", required=True)
    retention = commands.add_parser("retention", help="remove the rows past the retention of their category")
    retention.add_argument("--dry-run", action="store_true", help="print the counts, change nothing")
    retention.set_defaults(handler=cmd_retention)
    purge_command = commands.add_parser("purge", help="remove the rows of one category older than a number of days")
    purge_command.add_argument("--category", required=True, choices=[category.value for category in AuditCategory])
    purge_command.add_argument("--older-than-days", required=True, type=int)
    purge_command.add_argument("--dry-run", action="store_true", help="print the count, change nothing")
    purge_command.set_defaults(handler=cmd_purge)
    listing = commands.add_parser("list", help="the archive folders")
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(handler=cmd_list)
    verify = commands.add_parser("verify", help="check an archive folder against its manifest")
    verify.add_argument("archive")
    verify.set_defaults(handler=cmd_verify)
    return parser


async def run(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(await args.handler(args))
    except CodedError as exc:
        params = ", ".join(f"{name}={value}" for name, value in sorted(exc.params.items()))
        _error(f"refused: {exc.code.value} ({params})")
        return EXIT_REFUSED
    except PurgeRefused as exc:
        _error(f"refused: {exc.code}")
        return EXIT_REFUSED
    finally:
        await close_db()


def main(argv: Optional[List[str]] = None) -> int:
    os.umask(0o077)     # archive folders 0700, files 0600: the tool's user only
    return asyncio.run(run(argv))


if __name__ == "__main__":
    sys.exit(main())
