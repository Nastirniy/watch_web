#!/usr/bin/env python3
"""
Media maintenance commands.

Usage:
    python -m app.backend.cli.media_tools cleanup-legacy-thumbnails [--dry-run]
    python -m app.backend.cli.media_tools reconcile-posters [--retry-failed]
    python -m app.backend.cli.media_tools poster-status
    python -m app.backend.cli.media_tools reconcile-storyboards [--retry-failed]
    python -m app.backend.cli.media_tools storyboard-status
    python -m app.backend.cli.media_tools probe-missing [--limit N] [--all]
    python -m app.backend.cli.media_tools expire-uploads
    python -m app.backend.cli.media_tools sweep-nginx-temp [--max-age-hours N]
    python -m app.backend.cli.media_tools sweep-report-temp [--max-age-hours N]
    python -m app.backend.cli.media_tools init-media-root
    python -m app.backend.cli.media_tools check-media-root [--if-production]

cleanup-legacy-thumbnails removes the *_thumb_small|medium|large.jpg files the
old pipeline wrote next to the originals. Thumbnails are now rendered on
demand, so these files are dead weight.

init-media-root writes the marker file (bootstrap/media_root.py) into the existing media directory of a new install,
once the directory or share is mounted (idempotent; a missing directory is refused, exit 3; refused too when the
database holds media rows whose newest files are not on disk there, unless --force). check-media-root runs the check
of the services and WRITES NOTHING: exit 0 usable, 3 refused (the MEDIA ROOT CHECK FAILED line). With --adopt it does
what a service start does and writes the marker into an unmarked folder with files when the database proves it is the
media root (the api image runs it so before uvicorn); with --prove it runs that proof and writes nothing
(release.sh runs it with the target image before it switches a release). --if-production does nothing in another environment.
Only a service start (--adopt) and init-media-root ever write the marker. In production the commands that work on the
media directory (cleanup-legacy-thumbnails, reconcile-*, probe-missing, expire-uploads) refuse (exit 3) on a root
that is missing or unmarked; they never adopt. sweep-nginx-temp works on nginx's temp directory only; sweep-report-temp on <storage.temp_path>/reports only
(leftover report_*.xlsx of a killed process, older than 1 hour by default; the media worker does it too).
"""
import argparse
import asyncio
import re
import sys
from pathlib import Path
from typing import List, Optional

from app.backend.config import settings

LEGACY_THUMB_RE = re.compile(r"_thumb_(small|medium|large)\.jpg$", re.IGNORECASE)


def _storage_root() -> Path:
    root = Path(settings.storage.upload_path)
    return root if root.is_absolute() else root.resolve()


def cleanup_legacy_thumbnails(dry_run: bool) -> int:
    root = _storage_root()
    removed = 0
    freed = 0
    for path in root.rglob("*_thumb_*.jpg"):
        if not LEGACY_THUMB_RE.search(path.name) or not path.is_file():
            continue
        size = path.stat().st_size
        print(f"{'would remove' if dry_run else 'removing'} {path.relative_to(root).as_posix()} ({size} bytes)")
        if not dry_run:
            path.unlink()
        removed += 1
        freed += size
    print(f"{'would remove' if dry_run else 'removed'} {removed} file(s), {freed / (1024 * 1024):.1f} MB")
    return 0


async def reconcile_posters(retry_failed: bool) -> int:
    from app.backend.database import close_db, get_session_maker
    from app.backend.services.media.jobs import reconcile_posters as reconcile

    session_maker = await get_session_maker()
    try:
        async with session_maker() as session:
            counts = await reconcile(session, _storage_root(), retry_failed=retry_failed)
        for key, value in counts.items():
            print(f"{key}: {value}")
    finally:
        await close_db()
    return 0


async def poster_status() -> int:
    from app.backend.database import close_db, get_session_maker
    from app.backend.services.media.jobs import is_stale, poster_counts, worker_heartbeats

    session_maker = await get_session_maker()
    try:
        async with session_maker() as session:
            counts = await poster_counts(session)
            workers = await worker_heartbeats(session)
        print("posters:")
        for key, value in counts.items():
            print(f"  {key}: {value}")
        print("workers:")
        if not workers:
            print("  none registered")
        for worker in workers:
            state = "stale" if is_stale(worker.last_seen_at) else "alive"
            print(f"  {worker.name} {state} last_seen={worker.last_seen_at} done={worker.jobs_done} failed={worker.jobs_failed}")
    finally:
        await close_db()
    return 0


async def reconcile_storyboards_command(retry_failed: bool) -> int:
    from app.backend.database import close_db, get_session_maker
    from app.backend.services.media.storyboard_jobs import reconcile_storyboards as reconcile

    session_maker = await get_session_maker()
    try:
        async with session_maker() as session:
            counts = await reconcile(session, _storage_root(), retry_failed=retry_failed)
        for key, value in counts.items():
            print(f"{key}: {value}")
    finally:
        await close_db()
    return 0


async def storyboard_status() -> int:
    from app.backend.database import close_db, get_session_maker
    from app.backend.services.media.storyboard_jobs import latest_storyboard_errors, storyboard_counts

    session_maker = await get_session_maker()
    try:
        async with session_maker() as session:
            counts = await storyboard_counts(session)
            errors = await latest_storyboard_errors(session)
        print("storyboards:")
        for key, value in counts.items():
            print(f"  {key}: {value}")
        if errors:
            print("latest errors:")
            for media_id, status_value, attempts, error in errors:
                print(f"  media {media_id} {status_value} attempts={attempts}: {error}")
    finally:
        await close_db()
    return 0


async def probe_missing(limit: int, refresh: bool = False) -> int:
    """Fill duration/codec/playback_type for video and audio rows that have none (existing uploads).

    refresh (--all) probes every video and audio row again and reads the size of every image again: rows stored
    before sizes were reported as displayed (vertical phone videos, EXIF-rotated photos) get the displayed size.
    """
    from sqlmodel import col, select

    from app.backend import database
    from app.backend.enums.general import TIMED_MEDIA_TYPES, MediaType
    from app.backend.models.media import MediaFile
    from app.backend.services.media import probe
    from app.backend.utils.columns import not_archived

    ffmpeg, ffprobe = probe.resolve_tools()
    if not ffmpeg and not ffprobe:
        print("neither ffprobe nor ffmpeg is available")
        return 1
    root = _storage_root()
    session_maker = await database.get_session_maker()
    done = failed = 0
    try:
        async with session_maker() as session:
            query = select(MediaFile).where(not_archived(MediaFile),
                                            col(MediaFile.media_type).in_(sorted(TIMED_MEDIA_TYPES)))
            if not refresh:
                query = query.where(col(MediaFile.playback_type).is_(None))
            rows = (await session.exec(query.order_by(col(MediaFile.id)).limit(limit))).all()
            for row in rows:
                values = probe.metadata_for(row.resolve_path(root), row.mime_type, ffmpeg, ffprobe)
                if not values:
                    failed += 1
                    print(f"media {row.id}: probe failed ({row.stored_filename})")
                    continue
                for key, value in values.items():
                    setattr(row, key, value)
                done += 1
                print(f"media {row.id}: {values.get('playback_type')} duration={values.get('duration_seconds')} "
                      f"size={values.get('width')}x{values.get('height')}")
            if refresh:
                images = (await session.exec(
                    select(MediaFile).where(not_archived(MediaFile), col(MediaFile.media_type) == MediaType.IMAGE.value)
                    .order_by(col(MediaFile.id)).limit(limit)
                )).all()
                for row in images:
                    size = probe.image_dimensions(row.resolve_path(root))
                    if size is None:
                        failed += 1
                        print(f"media {row.id}: image size unreadable ({row.stored_filename})")
                        continue
                    row.width, row.height = size
                    done += 1
                    print(f"media {row.id}: image {size[0]}x{size[1]}")
            await session.commit()
    finally:
        await database.close_db()
    print(f"probed {done} file(s), {failed} failed")
    return 0


async def expire_uploads() -> int:
    """Expire abandoned resumable upload sessions and delete their part files (the worker does this too)"""
    from app.backend.database import close_db, get_session_maker
    from app.backend.services.media.uploads import expire_sessions

    session_maker = await get_session_maker()
    try:
        async with session_maker() as session:
            counts = await expire_sessions(session, _storage_root())
        for key, value in counts.items():
            print(f"{key}: {value}")
    finally:
        await close_db()
    return 0


def sweep_nginx_temp(max_age_hours: float) -> int:
    """Delete leftovers in nginx's upload temp directory (requests the API refused before its handler ran)"""
    from app.backend.services.media.uploads import sweep_nginx_temp as sweep

    result = sweep(Path(settings.storage.nginx_upload_temp_path), max_age_hours * 3600)
    print(f"removed {result.files} file(s), {result.bytes / (1024 * 1024):.1f} MB")
    if result.skipped:
        print(f"skipped {result.skipped} file(s) that could not be read or deleted (see the log)")
    return 0


def sweep_report_temp(max_age_hours: float) -> int:
    """Delete report files left by a process that died in the middle of POST /observations/report"""
    from app.backend.services.reports.files import sweep_report_temp as sweep

    result = sweep(settings.storage.temp_path, max_age_hours * 3600)
    print(f"removed {result.files} file(s), {result.bytes / (1024 * 1024):.1f} MB")
    if result.skipped:
        print(f"skipped {result.skipped} file(s) that could not be read or deleted (see the log)")
    return 0


async def init_media_root(force: bool) -> int:
    """Write the marker into the existing media directory (a new install, after the share is mounted). Refused
    unless --force when the database holds media rows and the newest are not on disk under the directory"""
    from app.backend.bootstrap import media_root
    from app.backend.database import close_db

    path = settings.storage.upload_path
    status = await asyncio.to_thread(media_root.inspect_media_root, path)
    if status.state is media_root.MediaRootState.MARKED:
        print(f"{path} already has {media_root.MARKER_NAME}")
        return 0
    if not status.usable and status.state is not media_root.MediaRootState.EMPTY:
        print(media_root.refusal("init-media-root", status))
        return 3
    if not force:
        try:
            proof = await media_root.prove_root(path, "init-media-root")
        except media_root.MediaRootError as refused:
            print(str(refused))
            return 3
        finally:
            await close_db()
        if proof.has_rows and not proof.proven:
            print(media_root.init_refusal(path, proof))
            return 3
    try:
        await asyncio.to_thread(media_root.write_marker, Path(path))
    except OSError as exc:
        print(f"cannot write {media_root.MARKER_NAME} in {path} ({media_root.errno_name(exc)})")
        return 3
    print(f"wrote {media_root.MARKER_NAME} in {path}")
    return 0


async def check_media_root_command(if_production: bool, adopt: bool, prove: bool = False) -> int:
    """The check of the services, without starting one: read-only unless --adopt (what a service start does: the
    database proves an unmarked folder with files, then the marker is written). --prove runs the database's proof
    alone, writing nothing (release.sh runs it with the target image before it switches a release)"""
    from app.backend.bootstrap import media_root
    from app.backend.database import close_db

    try:
        if prove:
            status = await media_root.prove_media_root(settings.storage.upload_path, "api")
        elif if_production:
            checked = await media_root.check_media_root(settings, "api", adopt=adopt)
            if checked is None:
                return 0
            status = checked
        else:
            status = await media_root.enforce_media_root(settings.storage.upload_path, "api", adopt=adopt)
    except media_root.MediaRootError as refused:
        print(str(refused))
        return 3
    finally:
        await close_db()
    print(f"media root {status.path}: ok")
    return 0


def refuse_unmarked_media_root(command: str) -> int:
    """Production: a command that works on the media directory needs the real one (read-only, never adopts).
    0 to go on, else the exit code after the MEDIA ROOT CHECK FAILED line"""
    from app.backend.bootstrap import media_root

    try:
        media_root.require_media_root(settings, command)
    except media_root.MediaRootError as refused:
        print(str(refused))
        return 3
    return 0


# These work on files under the media root (sweep-nginx-temp only on nginx's temp directory: not listed)
NEEDS_MEDIA_ROOT = frozenset({"cleanup-legacy-thumbnails", "reconcile-posters", "reconcile-storyboards",
                              "probe-missing", "expire-uploads"})


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Media maintenance commands")
    sub = parser.add_subparsers(dest="command", required=True)

    cleanup = sub.add_parser("cleanup-legacy-thumbnails", help="delete *_thumb_*.jpg files written by the old pipeline")
    cleanup.add_argument("--dry-run", action="store_true", help="list files without deleting them")

    reconcile = sub.add_parser("reconcile-posters", help="repair poster state against the filesystem")
    reconcile.add_argument("--retry-failed", action="store_true", help="also re-queue videos whose extraction failed")

    sub.add_parser("poster-status", help="queue depth and worker heartbeats")

    reconcile_sb = sub.add_parser("reconcile-storyboards", help="repair storyboard state against the filesystem")
    reconcile_sb.add_argument("--retry-failed", action="store_true", help="also re-queue videos whose storyboard generation failed")

    sub.add_parser("storyboard-status", help="storyboard jobs by status")

    probe = sub.add_parser("probe-missing", help="fill duration, codecs and playback_type for existing video and audio rows")
    probe.add_argument("--limit", type=int, default=1000)
    probe.add_argument("--all", action="store_true",
                       help="probe every video and audio row again and re-read image sizes (sizes as displayed)")

    sub.add_parser("expire-uploads", help="expire abandoned resumable upload sessions")

    sweep_temp = sub.add_parser("sweep-nginx-temp", help="delete old files in the nginx upload temp directory")
    sweep_temp.add_argument("--max-age-hours", type=float, default=None,
                            help="age of a leftover (default: storage.nginx_upload_temp_max_age_hours)")

    sweep_report = sub.add_parser("sweep-report-temp", help="delete old leftover report files in <temp_path>/reports")
    sweep_report.add_argument("--max-age-hours", type=float, default=1.0, help="age of a leftover (default: 1)")

    sub.add_parser("init-media-root", help="write the marker file into the existing media directory (new install)")

    sub.choices["init-media-root"].add_argument(
        "--force", action="store_true",
        help="write the marker although the database holds media rows that are not on disk here (check first)")

    check_root = sub.add_parser("check-media-root", help="exit 0 when the media root is usable, 3 when it is refused "
                                                         "(read-only unless --adopt)")
    check_root.add_argument("--if-production", action="store_true", help="check only when app.environment is production")
    mode = check_root.add_mutually_exclusive_group()
    mode.add_argument("--adopt", action="store_true",
                      help="as a service start does: write the marker into an unmarked folder with files when "
                           "the database proves it is the media root")
    mode.add_argument("--prove", action="store_true",
                      help="only the database's proof for an unmarked folder with files; writes nothing")

    args = parser.parse_args(argv)
    if args.command == "init-media-root":
        return asyncio.run(init_media_root(args.force))
    if args.command == "check-media-root":
        return asyncio.run(check_media_root_command(args.if_production, args.adopt, args.prove))
    if args.command in NEEDS_MEDIA_ROOT:
        refused = refuse_unmarked_media_root(args.command)
        if refused:
            return refused
    if args.command == "cleanup-legacy-thumbnails":
        return cleanup_legacy_thumbnails(args.dry_run)
    if args.command == "reconcile-posters":
        return asyncio.run(reconcile_posters(args.retry_failed))
    if args.command == "poster-status":
        return asyncio.run(poster_status())
    if args.command == "reconcile-storyboards":
        return asyncio.run(reconcile_storyboards_command(args.retry_failed))
    if args.command == "storyboard-status":
        return asyncio.run(storyboard_status())
    if args.command == "probe-missing":
        return asyncio.run(probe_missing(args.limit, refresh=args.all))
    if args.command == "expire-uploads":
        return asyncio.run(expire_uploads())
    if args.command == "sweep-nginx-temp":
        hours = args.max_age_hours if args.max_age_hours is not None else settings.storage.nginx_upload_temp_max_age_hours
        return sweep_nginx_temp(hours)
    if args.command == "sweep-report-temp":
        return sweep_report_temp(args.max_age_hours)
    return 1


if __name__ == "__main__":
    sys.exit(main())
