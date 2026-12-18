"""Media worker: extracts video posters and storyboards.

Runs as its own process (a second container from the same image, or a plain
systemd unit). It polls the database for claimable jobs, runs ffmpeg in a
thread with a hard timeout, writes the result atomically and records the
outcome. Image thumbnails never come through here: imgproxy renders them on
demand.

Two queues share the `poster.concurrency` places. Posters (media_files rows)
come first on every loop turn; a storyboard (video_storyboards rows) is claimed
only when no poster was, and at most `storyboard.slots` run at once. Slots stay
below the concurrency, so a poster always finds a free place: a storyboard
never delays a poster.

    python -m app.backend.workers.media_worker

Stops cleanly on SIGTERM / SIGINT: running posters finish, running storyboards
are stopped and given back to the queue (a storyboard may take far longer than
the stop grace period), unstarted claims are released, the heartbeat row is
removed.
"""
from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, Optional

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.build_info import build_info
from app.backend.config import settings
from app.backend.models.media import MediaFile
from app.backend.models.storyboard import VideoStoryboard, storyboard_relative_dir
from app.backend.services import idempotency
from app.backend.services.events import cleanup as events_cleanup
from app.backend.services.media import jobs, storyboard_jobs, uploads
from app.backend.services.media.posters import POLL_SECONDS as TOOL_POLL_SECONDS
from app.backend.services.media.posters import STOP_GRACE_SECONDS as TOOL_STOP_GRACE_SECONDS
from app.backend.services.media.posters import PosterCancelled, PosterError, make_poster, resolve_binary
from app.backend.services.media.probe import has_no_video_stream, metadata_for, resolve_tools
from app.backend.services.media.storyboards import (
    StoryboardCancelled,
    StoryboardError,
    StoryboardPlan,
    StoryboardResult,
    extract_storyboard,
    plan_storyboard,
)
from app.backend.services.moves import pending as moves
from app.backend.services.moves import queue as move_queue
from app.backend.services.reports.files import sweep_report_temp
from app.backend.services.scope import tree_changes as scope_tree_changes
from app.backend.utils.containment import contained
from app.backend.utils.logging_config import get_logger
from app.backend.workers import alive

_logger = get_logger("media_worker")

WORKER_KIND = "media"
EVENTS_CLEANUP_SECONDS = 60
# A running job renews its lease every half lease, never more often than this
LEASE_RENEW_MIN_SECONDS = 5
# How long a stop waits for the round in flight of the heartbeat, sweep, moves and events loops to end by itself
# (a round still running then is cancelled)
LOOPS_STOP_SECONDS = 20
# What a stop waits for at most, in seconds. No job is waited for to its end: a stop sets the cancel events, the
# ffmpeg or ffprobe of every running poster and storyboard is stopped within a poll interval (killed after the
# grace when it ignores the request) and the job is given back, its attempt not counted. poster.timeout_seconds
# is no part of it: it limits one ffmpeg run, and a poster job is a probe and up to four runs (about 230 s at the
# defaults), far beyond what Docker gives a stop. Then the loops. The sum stays below the stop_grace_period of the
# media-worker service (ENV.md, tests/infra/test_deployment_images.py)
JOBS_STOP_SECONDS = TOOL_POLL_SECONDS + TOOL_STOP_GRACE_SECONDS + 5      # the tool, then the give-back UPDATE
STOP_SECONDS = JOBS_STOP_SECONDS + LOOPS_STOP_SECONDS

# Signature of the poster extractor so tests can inject a fake:
# (source, target) -> None, raising PosterError on failure
Extractor = Callable[[Path, Path], None]

# Signature of the storyboard extractor so tests can inject a fake:
# (source, target_dir, plan, cancel) -> StoryboardResult, raising StoryboardError on failure
# and StoryboardCancelled once cancel is set (the worker is stopping)
StoryboardExtractor = Callable[[Path, Path, StoryboardPlan, threading.Event], StoryboardResult]


class MediaWorker:
    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        storage_root: Path,
        name: Optional[str] = None,
        extractor: Optional[Extractor] = None,
        concurrency: Optional[int] = None,
        storyboard_extractor: Optional[StoryboardExtractor] = None,
    ) -> None:
        self.concurrency = concurrency or settings.storage.poster.concurrency
        storyboard = settings.storage.storyboard
        if storyboard.enabled and storyboard.slots >= self.concurrency:
            raise ValueError(
                f"storage.storyboard.slots ({storyboard.slots}) must be below storage.poster.concurrency "
                f"({self.concurrency}) so a poster always finds a free place: raise the concurrency, "
                f"lower the slots or set storage.storyboard.enabled = false"
            )
        self.session_maker = session_maker
        self.storage_root = storage_root
        self.hostname = socket.gethostname()
        self.pid = os.getpid()
        self.name = name or f"{WORKER_KIND}@{self.hostname}:{self.pid}"
        # Set on stop: the ffmpeg / ffprobe of every running poster job is stopped (PosterCancelled) and the job
        # given back. One event for all posters: a stop is the only reason to cancel one
        self._posters_cancel = threading.Event()
        self.extractor = extractor or self._default_extractor(self._posters_cancel)
        self.storyboard_extractor = storyboard_extractor or self._default_storyboard_extractor()
        self.started_at = datetime.now(timezone.utc)
        self.jobs_done = 0
        self.jobs_failed = 0
        self._stop = asyncio.Event()
        self._running: set[asyncio.Task] = set()
        # Storyboard jobs among _running; counted when claimed, so the slots limit is exact
        self._storyboards_running = 0
        # Cancel events of the running storyboards, set on stop
        self._storyboard_cancels: set[threading.Event] = set()

    # ---- setup ---------------------------------------------------------

    @staticmethod
    def _require_ffmpeg() -> str:
        configured = settings.storage.ffmpeg_path
        ffmpeg = resolve_binary(configured, imageio_fallback=True)
        if not ffmpeg:
            raise RuntimeError(
                f"ffmpeg not found (storage.ffmpeg_path={configured!r}); install ffmpeg or the imageio-ffmpeg package"
            )
        return ffmpeg

    @staticmethod
    def _default_storyboard_extractor() -> StoryboardExtractor:
        cfg = settings.storage
        ffmpeg = MediaWorker._require_ffmpeg()

        def extract(source: Path, target_dir: Path, plan: StoryboardPlan, cancel: threading.Event) -> StoryboardResult:
            return extract_storyboard(source, target_dir, plan, cfg.storyboard, ffmpeg, cancel=cancel)

        return extract

    @staticmethod
    def _default_extractor(cancel: threading.Event) -> Extractor:
        cfg = settings.storage
        ffmpeg = MediaWorker._require_ffmpeg()
        ffprobe = resolve_binary(cfg.ffprobe_path)
        if not ffprobe:
            _logger.warning("ffprobe not found; durations will be read from ffmpeg output instead")
        _logger.info(f"ffmpeg: {ffmpeg}; ffprobe: {ffprobe or 'not available'}")

        def extract(source: Path, target: Path) -> None:
            result = make_poster(source, target, cfg.poster, ffmpeg, ffprobe, cancel=cancel)
            _logger.debug(f"poster {target.name}: seek={result.seek_seconds:.1f}s duration={result.duration_seconds}")

        return extract

    def request_stop(self) -> None:
        if not self._stop.is_set():
            _logger.info("stop requested; stopping running posters and storyboards (given back to the queue)")
            self._stop.set()
        self._posters_cancel.set()
        self._cancel_storyboards()

    def _cancel_storyboards(self) -> None:
        for cancel in self._storyboard_cancels:
            cancel.set()

    # ---- job processing ------------------------------------------------

    async def process(self, media: MediaFile) -> bool:
        """Extract the poster for one claimed row and record the outcome. True on success."""
        source = media.resolve_path(self.storage_root)
        target = media.resolve_poster_path(self.storage_root)
        done = asyncio.Event()
        renew = asyncio.create_task(self._renew_lease_loop(media.id, done))
        try:
            # A job failure of the worker loop (PosterError, OSError, anything from ffmpeg): recorded on the row below
            with contained(f"poster job media={media.id}", log=False) as guard:
                if target is None:
                    raise PosterError("row is not a video")
                _logger.info(f"poster job media={media.id} attempt={media.poster_attempts} source={source.name}")
                metadata = None
                if media.duration_seconds is None or media.playback_type is None:
                    metadata = await asyncio.to_thread(self._probe, source, media.mime_type)
                if has_no_video_stream({"video_codec": media.video_codec, "audio_codec": media.audio_codec, **(metadata or {})}):
                    # Only audio in the file: no frame to extract, now or after any number of retries
                    async with self.session_maker() as session:
                        owned = await jobs.mark_poster_unsupported(session, media.id, worker=self.name, metadata=metadata or None)
                    _logger.info(f"poster job media={media.id}: no video stream, unsupported{'' if owned else ' (lease lost)'}")
                    return False
                await asyncio.to_thread(self.extractor, source, target)
                async with self.session_maker() as session:
                    owned = await jobs.complete_poster(session, media.id, self.name, metadata=metadata or None)
                if not owned:
                    _logger.warning(f"poster job media={media.id}: lease lost before completion, result kept on disk")
                    return False
                self.jobs_done += 1
                _logger.info(f"poster ready media={media.id} -> {target.relative_to(self.storage_root).as_posix()}")
            # A stop reached ffmpeg, which may fail just before the cancel: a run ended by a stop is never a failure
            # of the file (as for storyboards)
            if isinstance(guard.error, PosterCancelled) or (guard.error is not None and self._posters_cancel.is_set()):
                return await self._give_back_poster(media.id)
            if guard.error is not None:
                message = f"{type(guard.error).__name__}: {guard.error}"
                async with self.session_maker() as session:
                    new_status = await jobs.fail_poster(session, media.id, self.name, message)
                self.jobs_failed += 1
                _logger.error(f"poster job media={media.id} failed ({new_status or 'lease lost'}): {message}")
                return False
        finally:
            await self._end_lease(done, renew)
        await self._enqueue_storyboard(media.id)
        return True

    async def _enqueue_storyboard(self, media_id: int) -> None:
        """Queue the storyboard of a video whose poster just became ready (its duration is known then).

        The row is read again in a session of its own: the poster job may have just stored the
        probed duration, and enqueue_storyboard commits (or rolls back) the session it is given.
        """
        # Worker loop: the poster is done either way; the sweep or the reconciliation on start queues it
        with contained(f"storyboard enqueue media={media_id} failed"):
            async with self.session_maker() as session:
                media = await session.get(MediaFile, media_id)
                if media is not None and await storyboard_jobs.enqueue_storyboard(session, media):
                    _logger.info(f"storyboard queued media={media_id}")

    async def process_storyboard(self, row: VideoStoryboard) -> bool:
        """Render the storyboard of one claimed row and record the outcome. True on success.

        A stop cancels it: ffmpeg is stopped and the row goes back to the queue without a failure.
        """
        media_id = row.media_id
        cancel = threading.Event()
        if self._stop.is_set():
            cancel.set()
        self._storyboard_cancels.add(cancel)
        done = asyncio.Event()
        renew = asyncio.create_task(self._renew_storyboard_lease_loop(media_id, done))
        try:
            # A job failure of the worker loop (StoryboardError, OSError, anything from ffmpeg): recorded below
            with contained(f"storyboard job media={media_id}", log=False) as guard:
                async with self.session_maker() as session:
                    media = await session.get(MediaFile, media_id)
                if media is None or media.duration_seconds is None:
                    raise StoryboardError("video row or its duration is missing")
                plan = plan_storyboard(media.duration_seconds, settings.storage.storyboard)
                source = media.resolve_path(self.storage_root)
                target_dir = self.storage_root / storyboard_relative_dir(media_id)
                _logger.info(
                    f"storyboard job media={media_id} attempt={row.attempts} step={plan.step_seconds}s "
                    f"frames={plan.frame_count} sheets={plan.sheet_count} source={source.name}"
                )
                if cancel.is_set():
                    raise StoryboardCancelled("the worker is stopping")
                result = await asyncio.to_thread(self.storyboard_extractor, source, target_dir, plan, cancel)
                async with self.session_maker() as session:
                    owned = await storyboard_jobs.complete_storyboard(session, media_id, self.name, plan, result)
                if not owned:
                    _logger.warning(f"storyboard job media={media_id}: lease lost before completion, result kept on disk")
                    return False
                self.jobs_done += 1
                _logger.info(
                    f"storyboard ready media={media_id} -> {storyboard_relative_dir(media_id)} sheets={result.sheet_count}"
                )
                return True
            # Only a failure gets here. A stop first: StoryboardCancelled, or a process-group stop signal (systemd)
            # that reached ffmpeg too, which may fail just before the cancel: a run ended by a stop is never a
            # failure of the video
            if cancel.is_set() or isinstance(guard.error, StoryboardCancelled):
                return await self._give_back_storyboard(media_id)
            message = f"{type(guard.error).__name__}: {guard.error}"
            async with self.session_maker() as session:
                new_status = await storyboard_jobs.fail_storyboard(session, media_id, self.name, message)
            self.jobs_failed += 1
            _logger.error(f"storyboard job media={media_id} failed ({new_status or 'lease lost'}): {message}")
            return False
        finally:
            self._storyboard_cancels.discard(cancel)
            await self._end_lease(done, renew)

    async def _give_back_poster(self, media_id: int) -> bool:
        """Return a poster job stopped by a shutdown to the queue, the attempt not counted. Always False."""
        async with self.session_maker() as session:
            released = await jobs.release_poster(session, media_id, self.name)
        _logger.info(f"poster job media={media_id} stopped by shutdown; {'back in the queue' if released else 'lease lost'}")
        return False

    async def _give_back_storyboard(self, media_id: int) -> bool:
        """Return a storyboard stopped by a shutdown to the queue, the attempt not counted. Always False."""
        async with self.session_maker() as session:
            released = await storyboard_jobs.release_storyboard(session, media_id, self.name)
        outcome = "back in the queue" if released else "lease lost"
        _logger.info(f"storyboard job media={media_id} stopped by shutdown; {outcome}")
        return False

    def _probe(self, source: Path, mime_type: str) -> dict:
        """Codec and duration metadata; empty when ffprobe cannot read the file (metadata_for: a PosterError) or its
        output cannot be parsed (a ValueError, json.JSONDecodeError included): no metadata never fails the poster
        job. A bug is not caught here: it fails the job (process)"""
        try:
            ffmpeg, ffprobe = resolve_tools()
            return metadata_for(source, mime_type, ffmpeg, ffprobe, cancel=self._posters_cancel)
        except ValueError as exc:
            _logger.warning(f"probe failed for {source.name}: {exc}")
            return {}

    async def _renew_lease_loop(self, media_id: int, done: asyncio.Event) -> None:
        await self._keep_lease(media_id, "poster", jobs.renew_lease, settings.storage.poster.lease_seconds, done)

    async def _renew_storyboard_lease_loop(self, media_id: int, done: asyncio.Event) -> None:
        await self._keep_lease(
            media_id, "storyboard", storyboard_jobs.renew_storyboard_lease, settings.storage.storyboard.lease_seconds,
            done,
        )

    async def _keep_lease(
        self, media_id: int, kind: str, renew: Callable[..., Awaitable[bool]], lease_seconds: int, done: asyncio.Event
    ) -> None:
        """Renew the claim of a running job every half lease until the job says it is done or the lease is lost.
        Ended through done, never by a cancel: a renewal in flight finishes (_end_lease). A renewal the database
        fails (a lost connection, a deadlock) does not end the renewing: the next one, half a lease later, tries
        again while the claim still holds; the failures of one job are logged once"""
        interval = max(LEASE_RENEW_MIN_SECONDS, lease_seconds // 2)
        failed_before = False
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), timeout=interval)
                continue
            except asyncio.TimeoutError:
                pass
            # Worker loop: one failed renewal must not leave a long job without its lease for the rest of its run
            with contained(f"{kind} job media={media_id}: lease renewal failed, trying again every {interval} s",
                           level="WARNING", log=not failed_before) as guard:
                async with self.session_maker() as session:
                    if not await renew(session, media_id, self.name):
                        _logger.warning(f"{kind} job media={media_id}: could not renew lease")
                        return
            failed_before = failed_before or guard.error is not None

    @staticmethod
    async def _end_lease(done: asyncio.Event, renew: "asyncio.Task[None]") -> None:
        """The job has ended: stop renewing its claim and wait for a renewal in flight (one UPDATE). Not a cancel: a
        task cancelled inside a database call loses its connection (SQLAlchemy invalidates it as after a disconnect).
        The renewing contains its own failures (_keep_lease): what is left is a bug, one warning line, and the job's
        outcome, recorded already, stands"""
        done.set()
        with contained("lease renewal task failed", level="WARNING"):   # worker loop: never fails the finished job
            await renew

    async def claim_and_run_once(self) -> bool:
        """Claim one job and process it. False when the queue is empty."""
        media = await self._claim_poster()
        if media is None:
            return False
        await self.process(media)
        return True

    async def _claim_poster(self) -> Optional[MediaFile]:
        """Fail the claims whose last attempt took their worker down, then claim the next poster job"""
        async with self.session_maker() as session:
            failed = await jobs.fail_exhausted_posters(session)
            if failed:
                _logger.error(f"{failed} poster job(s) failed: {jobs.WORKER_STOPPED_ERROR}")
            return await jobs.claim_next_poster(session, self.name)

    async def _claim_storyboard(self) -> Optional[VideoStoryboard]:
        """Fail the claims whose last attempt took their worker down, then claim the next storyboard job"""
        async with self.session_maker() as session:
            failed = await storyboard_jobs.fail_exhausted_storyboards(session)
            if failed:
                _logger.error(f"{failed} storyboard job(s) failed: {jobs.WORKER_STOPPED_ERROR}")
            return await storyboard_jobs.claim_next_storyboard(session, self.name)

    # ---- loops ---------------------------------------------------------

    async def _sweep_loop(self) -> None:
        """Every sweep interval: expire abandoned resumable uploads and remove their part files, remove idempotency keys
        older than a day and versions of the scope tree older than ten minutes, and queue the
        storyboards of videos that became eligible while the worker runs (a duration filled in by probe-missing, an
        enqueue that failed); database only, the filesystem part of the reconciliation runs at start"""
        interval = settings.storage.upload.sweep_interval_seconds
        while not self._stop.is_set():
            with contained("upload sessions sweep failed", level="WARNING"):  # worker loop: the next sweep tries again
                async with self.session_maker() as session:
                    counts = await uploads.expire_sessions(session, self.storage_root)
                if counts["expired"] or counts["cleaned"]:
                    _logger.info(f"upload sessions sweep: {counts}")
            # Idempotency keys older than a day (services/idempotency.py): delivery data, batches by id
            with contained("idempotency keys cleanup failed", level="WARNING"):  # worker loop: the next sweep tries again
                removed = await idempotency.remove_expired(self.session_maker)
                if removed:
                    _logger.info(f"idempotency keys: {removed} row(s) older than a day removed")
            # Versions of the scope tree older than ten minutes, the newest kept (services/scope/tree_changes.py)
            with contained("scope tree versions cleanup failed", level="WARNING"):  # worker loop: the next sweep tries again
                removed = await scope_tree_changes.remove_old(self.session_maker)
                if removed:
                    _logger.info(f"scope_tree_changes: {removed} old row(s) removed")
            # Report files of a request that died (services/reports/files.py)
            with contained("report temp sweep failed", level="WARNING"):  # worker loop: the next sweep tries again
                swept = await asyncio.to_thread(sweep_report_temp, settings.storage.temp_path)
                if swept.files:
                    _logger.info(f"report temp sweep: {swept.files} old file(s) removed")
            if settings.storage.storyboard.enabled:
                with contained("storyboard sweep failed", level="WARNING"):  # worker loop: the next sweep tries again
                    async with self.session_maker() as session:
                        queued = await storyboard_jobs.queue_missing_storyboards(session)
                    if queued:
                        _logger.info(f"storyboard sweep: queued {queued} video(s) without a row")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _events_cleanup_loop(self) -> None:
        """Every 60 s while events are on: rows of outbox_events past events.retention_seconds go (services/events/
        cleanup.py). Two media workers are safe; a failed run is logged and the next one tries again"""
        while not self._stop.is_set():
            with contained("outbox_events cleanup failed", level="WARNING"):  # worker loop: the next run tries again
                removed = await events_cleanup.clean(self.session_maker, settings.events.retention_seconds)
                if removed:
                    _logger.info(f"outbox_events: {removed} row(s) past retention removed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=EVENTS_CLEANUP_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def check_moves(self) -> None:
        """One look at every waiting move (services/moves/pending.py advance): a move nothing holds runs. A backup: the end of
        an upload and the requests that meet a move do the same, this catches a crash or a move nobody asks about"""
        async with self.session_maker() as session:
            move_ids = [move.id for move in await move_queue.waiting_moves(session)]
        for move_id in move_ids:
            # Worker loop: one move never stops the others, the next look tries again
            with contained(f"move {move_id}: check failed", level="WARNING"):
                async with self.session_maker() as session:
                    await moves.advance(session, move_id)

    async def _moves_loop(self) -> None:
        """Every moves.check_interval_seconds: check_moves"""
        interval = settings.moves.check_interval_seconds
        while not self._stop.is_set():
            with contained("moves check failed", level="WARNING"):  # worker loop: the next look tries again
                await self.check_moves()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    def heartbeat_details(self) -> str:
        """The details of the heartbeat row, shown by /media/posters/status; the release tag last"""
        return (
            f"running={len(self._running)} storyboards={self._storyboards_running} "
            f"concurrency={self.concurrency} version={build_info().version}"
        )

    async def write_heartbeat(self) -> None:
        """The heartbeat row, then the alive file the container's healthcheck reads (workers/alive.py)"""
        async with self.session_maker() as session:
            await jobs.heartbeat(
                session, self.name, WORKER_KIND, self.hostname, self.pid,
                self.started_at, self.jobs_done, self.jobs_failed,
                details=self.heartbeat_details(),
            )
        alive.touch()

    async def _heartbeat_loop(self) -> None:
        interval = settings.storage.poster.heartbeat_seconds
        alive.clear()   # a file of an earlier run of this container says nothing about this one
        while not self._stop.is_set():
            # Worker loop: a heartbeat task that died would restart the container (build_info's ValueError, the alive
            # file's OSError, the database): the next beat tries again
            with contained("heartbeat failed", level="WARNING"):
                await self.write_heartbeat()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _reconcile_storyboards_on_start(self) -> Optional[Dict[str, int]]:
        """Storyboard reconciliation at start; None when the filesystem under _derived/storyboards failed it.

        That OSError (an unreadable directory, a wrong owner) is logged and the worker goes on: posters never
        depend on storyboards, and the sweep loop queues missing rows without the filesystem.
        """
        try:
            async with self.session_maker() as session:
                return await storyboard_jobs.reconcile_storyboards(session, self.storage_root)
        except OSError as exc:
            _logger.error(
                f"storyboard reconcile on start failed, the worker goes on without it: {type(exc).__name__}: {exc}"
            )
            return None

    def _storyboard_slot_free(self) -> bool:
        config = settings.storage.storyboard
        return config.enabled and self._storyboards_running < config.slots

    async def run(self) -> None:
        cfg = settings.storage.poster
        storyboard = settings.storage.storyboard
        _logger.info(
            f"media worker {self.name} starting; storage={self.storage_root}; concurrency={self.concurrency}; "
            f"storyboard slots={storyboard.slots if storyboard.enabled else 'off'}"
        )
        async with self.session_maker() as session:
            counts = await jobs.reconcile_posters(session, self.storage_root)
        storyboard_counts = await self._reconcile_storyboards_on_start()
        _logger.info(f"reconcile on start: posters={counts} storyboards={storyboard_counts}")

        heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="heartbeat loop")
        sweep_task = asyncio.create_task(self._sweep_loop(), name="sweep loop")
        moves_task = asyncio.create_task(self._moves_loop(), name="moves loop")
        events_task = (asyncio.create_task(self._events_cleanup_loop(), name="events cleanup loop")
                       if settings.events.enabled else None)
        semaphore = asyncio.Semaphore(self.concurrency)
        idle_delay = cfg.poll_interval_seconds
        try:
            while not self._stop.is_set():
                await semaphore.acquire()
                if self._stop.is_set():
                    semaphore.release()
                    break
                # A poster first; a storyboard only when no poster is waiting and a slot is free
                media = await self._claim_poster()
                row = None
                if media is None and self._storyboard_slot_free():
                    row = await self._claim_storyboard()
                if media is not None:
                    task = asyncio.create_task(self._run_and_release(media, semaphore))
                elif row is not None:
                    self._storyboards_running += 1
                    task = asyncio.create_task(self._run_storyboard_and_release(row, semaphore))
                else:
                    semaphore.release()
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=idle_delay)
                    except asyncio.TimeoutError:
                        pass
                    idle_delay = min(idle_delay * 1.5, cfg.idle_poll_interval_seconds)
                    continue
                idle_delay = cfg.poll_interval_seconds
                self._running.add(task)
                task.add_done_callback(self._running.discard)
        finally:
            # Posters and storyboards stop now (also when the loop ends without request_stop, and a storyboard
            # that registers its cancel event later sees _stop at once): their tools are stopped, the jobs given back
            self._stop.set()
            self._posters_cancel.set()
            self._cancel_storyboards()
            if self._running:
                _logger.info(f"waiting for {len(self._running)} running job(s)")
                await asyncio.gather(*self._running, return_exceptions=True)
            await self._end_loops([task for task in (heartbeat_task, sweep_task, moves_task, events_task)
                                   if task is not None])
            async with self.session_maker() as session:
                released = await jobs.release_claims(session, self.name)
                released_storyboards = await storyboard_jobs.release_storyboard_claims(session, self.name)
                await jobs.remove_heartbeat(session, self.name)
            _logger.info(
                f"media worker {self.name} stopped; released={released} released_storyboards={released_storyboards} "
                f"done={self.jobs_done} failed={self.jobs_failed}"
            )

    @staticmethod
    async def _end_loops(loops: "list[asyncio.Task[None]]") -> None:
        """The heartbeat, sweep, moves and events loops after a stop: each ends by itself at its next look at _stop,
        so the round in flight finishes (a sweep or a move is not stopped half way) and no task outlives run(). Not a
        cancel: a task cancelled inside a database call loses its connection (SQLAlchemy invalidates it as after a
        disconnect). Only a round still running after LOOPS_STOP_SECONDS is cancelled, and awaited too"""
        _, late = await asyncio.wait(loops, timeout=LOOPS_STOP_SECONDS)
        for task in late:
            _logger.warning(f"media worker: the {task.get_name()} still runs {LOOPS_STOP_SECONDS} s after the stop; "
                            f"cancelled")
            task.cancel()
        await asyncio.gather(*loops, return_exceptions=True)

    async def _run_and_release(self, media: MediaFile, semaphore: asyncio.Semaphore) -> None:
        try:
            await self.process(media)
        finally:
            semaphore.release()

    async def _run_storyboard_and_release(self, row: VideoStoryboard, semaphore: asyncio.Semaphore) -> None:
        try:
            await self.process_storyboard(row)
        finally:
            self._storyboards_running -= 1
            semaphore.release()


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, worker: MediaWorker) -> None:
    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, worker.request_stop)
        except (NotImplementedError, RuntimeError):
            # Windows: add_signal_handler is unavailable; fall back to the signal module
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(worker.request_stop))


async def check_schema_or_exit() -> Optional[int]:
    """None when this release runs on the database's schema, else 3 after the one SCHEMA CHECK FAILED line (the
    worker never migrates: the api does; the restart policy starts the worker again, RELEASE.md)"""
    from app.backend.bootstrap.schema_range import SchemaOutOfRange, check_schema
    try:
        verdict = await check_schema("worker")
    except SchemaOutOfRange as refused:
        _logger.error(str(refused))
        return 3
    _logger.info(verdict.message)
    return None


async def check_media_root_or_exit() -> Optional[int]:
    """None when the media root is usable (or not production), else 3 after the one MEDIA ROOT CHECK FAILED line (the
    restart policy starts the worker again once the share is mounted)"""
    from app.backend.bootstrap.media_root import MediaRootError, check_media_root
    try:
        await check_media_root(settings, "worker")
    except MediaRootError as refused:
        _logger.error(str(refused))
        return 3
    return None


def _prepare_storage_root() -> Path:
    storage_root = Path(settings.storage.upload_path)
    if not storage_root.is_absolute():
        storage_root = storage_root.resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    return storage_root


async def main() -> int:
    from app.backend.database import close_db, get_session_maker

    refused = await check_schema_or_exit()
    if refused is not None:
        await close_db()
        return refused
    refused = await check_media_root_or_exit()
    if refused is not None:
        await close_db()
        return refused

    storage_root = await asyncio.to_thread(_prepare_storage_root)

    session_maker = await get_session_maker()
    try:
        # Raises on a configuration error (ffmpeg missing, storyboard slots not below the concurrency)
        worker = MediaWorker(session_maker, storage_root)
        _install_signal_handlers(asyncio.get_running_loop(), worker)
        await worker.run()
    finally:
        await close_db()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(0)
