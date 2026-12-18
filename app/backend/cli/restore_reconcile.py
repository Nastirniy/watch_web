#!/usr/bin/env python3
"""
Reconcile the media directory and the PKI store with the database after a restore (run in the api container;
BACKUPS.md, "Restore (rollback)").

Usage:
    python -m app.backend.cli.restore_reconcile            # dry run: what it would do
    python -m app.backend.cli.restore_reconcile --apply    # do it (one audit row)

The work is services/backups/reconcile.py. Media files no row names go to <upload_path>/_orphaned/<time>/, user guide
files and folders no user_guide_files row names (and .tmp- folders of interrupted guide uploads) to
<upload_path>/_orphaned/<time>/_guides/, certificate packages no row names (private keys) to
<store_dir>/.quarantine/<time>/. A file a row names again that sits under _orphaned (an undo after an --apply) moves
back; rows whose file is nowhere are listed. Nothing younger than 10 minutes is moved, hidden, NAS and Windows
metadata names are left alone, and nothing is deleted but derived posters and storyboards of ids without a row.

Id counters (services/backups/id_counters.py): where a file or folder on disk carries an id the database would hand
out again (after a restore into an empty database, which has no replaced data to read the counters from), --apply
raises the counter of that table past it, first, before anything is moved. Run it before the service opens to users
(BACKUPS.md, "Restore into an empty database"). A raise of more than 1 000 000 ids needs --allow-large-id-jump (a
counter cannot be lowered again: look at the file that carries the id first).

One --apply at a time: it holds an exclusive lock on <upload_path>/.restore-reconcile.lock (a hidden file, 0600, left
in place; the lock goes with the process) from before the plan is made until the audit row is committed. A second
--apply meanwhile prints "another --apply is running" and exits 3 at once, changing nothing; so does an --apply that
cannot open the lock file. The dry run takes no lock.

Exit code 1: something could not be moved (logged). Exit code 3: refused, nothing was moved. Before anything is
changed: another --apply is running; the media directory or the PKI store cannot be read; a folder cannot be listed (--allow-unreadable goes on
with what could be read); the database holds media files, guide files or certificate packages and not one of a kind
is on disk (a share that is not mounted is an empty folder; --allow-missing-files when they are really lost); a
raise is too large; in production the media directory has no .watch-web-media-root marker (the share is not mounted;
no flag goes around it). Or the database did not raise a counter (it waits 5 s for the table): counters of tables raised
before that one stay raised, which is harmless (a counter only goes up); run again.
"""
import argparse
import asyncio
import dataclasses
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.tokens.signing import is_production
from app.backend.bootstrap.media_root import MARKER_NAME, has_marker
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.services.audit import create_audit_log
from app.backend.services.backups.failures import BackupFailure
from app.backend.services.backups.id_counters import IdCounterRefused, IdCounters, counters_of
from app.backend.services.backups.locking import exclusive_lock
from app.backend.services.backups.reconcile import (
    ReconcileReport,
    apply_reconcile,
    plan_reconcile,
    raise_id_counters,
)

REFUSED = 3
LOCK_NAME = ".restore-reconcile.lock"

SECTIONS = (
    ("orphan_files", "media file without a row", "moved to _orphaned"),
    ("stale_derived", "derived file of an id without a row", "deleted"),
    ("returned_originals", "original of a row found under _orphaned", "moved back"),
    ("orphan_packages", "certificate package without a row", "moved to .quarantine"),
    ("orphan_guide_files", "user guide file or folder without a row", "moved to _orphaned"),
)


def _print_counters(report: ReconcileReport, applied: bool) -> None:
    if report.id_raises is None:
        print("id counters not checked (the database is not MariaDB)")
        return
    print(f"{len(report.id_raises)} id counter(s) below an id found on disk{' (raised)' if applied else ''}")
    for item in report.id_raises:
        print(f"  {item.table}: next id {item.next_id}, highest id on disk {item.highest_on_disk}: "
              f"{'raised' if applied else 'to raise'} to {item.raised_to}")
    if report.unreadable_folders:
        print(f"{len(report.unreadable_folders)} folder(s) could not be listed: the ids of their files are not known")
        for folder in report.unreadable_folders:
            print(f"  {folder}")


def _print(report: ReconcileReport, applied: bool) -> None:
    _print_counters(report, applied)
    for field, what, action in SECTIONS:
        items = getattr(report, field)
        print(f"{len(items)} {what}{' (' + action + ')' if applied else ''}")
        for item in items:
            print(f"  {item}")
    print(f"{len(report.missing_originals)} row(s) whose original is missing: {list(report.missing_originals)}")
    print(f"{len(report.missing_guide_files)} user guide file row(s) whose file is missing")
    for item in report.missing_guide_files:
        print(f"  guide {item.guide_id} file {item.file_id}: {item.file_name}")
    for item in report.failed:
        print(f"FAILED: {item} (see the log)")


async def run(session: AsyncSession, *, apply: bool, upload_path: Path, store_dir: Optional[Path],
              now: datetime, counters: Optional[IdCounters] = None, allow_large_id_jump: bool = False,
              allow_unreadable: bool = False, allow_missing_files: bool = False,
              require_marker: bool = False) -> int:
    with ExitStack() as held:
        # An unmarked root (a share not mounted) gets no lock file: nothing is ever written there, and the run below
        # refuses it with the marker line
        marked = not require_marker or await asyncio.to_thread(has_marker, str(upload_path))
        if apply and marked:
            # Before the plan: a plan made while another run works would be out of date when it applies
            lock_path = upload_path / LOCK_NAME
            try:
                await asyncio.to_thread(held.enter_context,
                                        exclusive_lock(lock_path, lambda: BackupFailure("busy")))
            except BackupFailure:
                print(f"restore_reconcile: another --apply is running ({lock_path}); nothing changed")
                return REFUSED
            except OSError as exc:
                print(f"restore_reconcile: cannot open the lock file {lock_path} ({type(exc).__name__}); "
                      f"nothing changed")
                return REFUSED
        return await _run_locked(session, apply=apply, upload_path=upload_path, store_dir=store_dir, now=now,
                                 counters=counters, allow_large_id_jump=allow_large_id_jump,
                                 allow_unreadable=allow_unreadable, allow_missing_files=allow_missing_files,
                                 require_marker=require_marker)


async def _run_locked(session: AsyncSession, *, apply: bool, upload_path: Path, store_dir: Optional[Path],
                      now: datetime, counters: Optional[IdCounters], allow_large_id_jump: bool,
                      allow_unreadable: bool, allow_missing_files: bool, require_marker: bool) -> int:
    report = await plan_reconcile(session, upload_path, store_dir, now, counters, allow_large_id_jump,
                                  allow_unreadable, allow_missing_files)
    if require_marker and not await asyncio.to_thread(has_marker, str(upload_path)):
        # The precise test for a share that is not mounted (bootstrap/media_root.py); no flag goes around it
        report = dataclasses.replace(report, blocked=(
            f"{upload_path} has no {MARKER_NAME} file: the media share is not mounted, or this is a new disk. "
            f"Mount the share (the marker comes back with its files); create the marker with media_tools "
            f"init-media-root only once the files are back", *report.blocked))
    if not apply:
        _print(report, applied=False)
        for line in report.blocked:
            print(f"--apply WOULD BE REFUSED: {line}")
        print("dry run: nothing changed; run again with --apply")
        return 0
    if report.blocked:
        _print_counters(report, applied=False)
        for line in report.blocked:
            print(f"REFUSED: {line}")
        print("nothing was changed or moved")
        return REFUSED
    if counters is not None and report.id_raises:
        # First, and a failure stops here with nothing moved: a new row must never get the id of files on disk
        try:
            await raise_id_counters(counters, report.id_raises)
        except IdCounterRefused as exc:
            print(f"REFUSED: {exc}")
            print("nothing was moved; counters of tables raised before this one stay raised (harmless: a counter "
                  "only goes up); run again")
            return REFUSED
    done = await asyncio.to_thread(apply_reconcile, report, upload_path, store_dir, now)
    _print(done, applied=True)
    # The event's params are part of the API contract: user guide files count as files (orphan_files) and as
    # originals (missing_originals); the printed report and the log tell them apart
    await create_audit_log(session, AuditEvent.DATABASE_RECONCILE, params={
        "orphan_files": len(done.orphan_files) + len(done.orphan_guide_files), "stale_derived": len(done.stale_derived),
        "returned_originals": len(done.returned_originals),
        "missing_originals": len(done.missing_originals) + len(done.missing_guide_files),
        "orphan_packages": len(done.orphan_packages), "failed": len(done.failed)})
    await session.commit()
    return 1 if done.failed else 0


async def _main(apply: bool, allow_large_id_jump: bool = False, allow_unreadable: bool = False,
                allow_missing_files: bool = False) -> int:
    from app.backend.database import close_db, get_session_maker
    session_maker = await get_session_maker()
    try:
        async with session_maker() as session:
            store = Path(settings.pki.store_dir) if settings.pki.store_dir else None
            return await run(session, apply=apply, upload_path=Path(settings.storage.upload_path), store_dir=store,
                             now=datetime.now(timezone.utc), counters=counters_of(session),
                             allow_large_id_jump=allow_large_id_jump, allow_unreadable=allow_unreadable,
                             allow_missing_files=allow_missing_files, require_marker=is_production(settings))
    finally:
        await close_db()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="restore_reconcile", description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="move and delete (default: dry run)")
    parser.add_argument("--allow-large-id-jump", action="store_true",
                        help="raise an id counter by more than 1 000 000 (a counter cannot be lowered again)")
    parser.add_argument("--allow-unreadable", action="store_true",
                        help="go on although a folder below the media directory or the store cannot be listed")
    parser.add_argument("--allow-missing-files", action="store_true",
                        help="go on although none of the files of a kind the database holds is on disk (really lost)")
    args = parser.parse_args(argv)
    return asyncio.run(_main(args.apply, args.allow_large_id_jump, args.allow_unreadable, args.allow_missing_files))


if __name__ == "__main__":
    sys.exit(main())
