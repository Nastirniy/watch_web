"""The media worker's loops contain whatever one round fails with (CLAUDE.md, Errors: the allowed broad catch of a
worker loop, through utils/containment.py): a bug is one line with its reason at the level of the loop (a traceback
only at ERROR), and the loop goes on to its next round. A dead heartbeat task would restart the container, a dead
sweep stop the sweeps."""
import asyncio
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from loguru import logger
from sqlmodel import col, select

from app.backend.config import settings
from app.backend.models.idempotency_key import IdempotencyKey
from app.backend.services import idempotency
from app.backend.services.events import cleanup as events_cleanup
from app.backend.services.media import jobs, storyboard_jobs, uploads
from app.backend.services.moves import pending as moves
from app.backend.services.moves import queue as move_queue
from app.backend.workers import alive, media_worker
from app.backend.workers.media_worker import MediaWorker
from tests.helpers import make_dictionary, make_media, make_observation, make_post, make_user


@pytest.fixture
def worker(session_maker, tmp_path) -> MediaWorker:
    return MediaWorker(session_maker, tmp_path, name="media@test:1", concurrency=4,
                       extractor=lambda source, target: None, storyboard_extractor=lambda *args: None)


@pytest.fixture
def lines():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record), level="DEBUG", format="{message}")
    yield captured
    logger.remove(sink)


def failures(lines) -> list:
    """(message, level, has a traceback) of every line about the bug"""
    return [(record["message"], record["level"].name, record["exception"] is not None)
            for record in lines if record["message"].endswith(": TypeError: bug")]


def bug_then_stop(worker: MediaWorker, calls: list, rounds: int = 2):
    """A round that always fails with a bug; the stop comes with the last of `rounds`"""
    async def fail(*args, **kwargs):
        calls.append(args)
        if len(calls) >= rounds:
            worker._stop.set()
        raise TypeError("bug")
    return fail


async def test_the_sweep_loop_goes_on_after_a_bug(worker, lines, monkeypatch):
    monkeypatch.setattr(settings.storage.upload, "sweep_interval_seconds", 0)
    monkeypatch.setattr(settings.storage.storyboard, "enabled", True)
    expired, keys, queued = [], [], []

    async def expire(*args, **kwargs):
        expired.append(args)
        raise TypeError("bug")

    async def remove_keys(*args, **kwargs):
        keys.append(args)
        raise TypeError("bug")

    monkeypatch.setattr(uploads, "expire_sessions", expire)
    monkeypatch.setattr(idempotency, "remove_expired", remove_keys)
    monkeypatch.setattr(storyboard_jobs, "queue_missing_storyboards", bug_then_stop(worker, queued))
    async with asyncio.timeout(5):
        await worker._sweep_loop()
    assert len(expired) == len(keys) == len(queued) == 2, "one failure never skips the other sweeps nor the next round"
    assert failures(lines) == [("upload sessions sweep failed: TypeError: bug", "WARNING", False),
                               ("idempotency keys cleanup failed: TypeError: bug", "WARNING", False),
                               ("storyboard sweep failed: TypeError: bug", "WARNING", False)] * 2


async def test_the_sweep_removes_expired_idempotency_keys(worker, db, monkeypatch):
    monkeypatch.setattr(settings.storage.upload, "sweep_interval_seconds", 0)
    monkeypatch.setattr(settings.storage.storyboard, "enabled", False)
    old = idempotency.IdempotentRequest.of(1, "create_observation", "k" * 16, {})
    young = idempotency.IdempotentRequest.of(2, "create_observation", "k" * 16, {})
    await idempotency.record(db, old, resource_id=1)
    await idempotency.record(db, young, resource_id=2)
    row = (await db.exec(select(IdempotencyKey).where(col(IdempotencyKey.user_id) == 1))).one()
    row.created_at = row.created_at - idempotency.KEY_LIFETIME - timedelta(minutes=1)
    db.add(row)
    await db.commit()
    real = idempotency.remove_expired

    async def remove_then_stop(*args, **kwargs):
        worker._stop.set()
        return await real(*args, **kwargs)

    monkeypatch.setattr(idempotency, "remove_expired", remove_then_stop)
    async with asyncio.timeout(5):
        await worker._sweep_loop()
    await db.commit()
    assert (await db.exec(select(IdempotencyKey.user_id))).all() == [2]


async def test_the_events_cleanup_loop_goes_on_after_a_bug(worker, lines, monkeypatch):
    monkeypatch.setattr(media_worker, "EVENTS_CLEANUP_SECONDS", 0)
    calls = []
    monkeypatch.setattr(events_cleanup, "clean", bug_then_stop(worker, calls))
    async with asyncio.timeout(5):
        await worker._events_cleanup_loop()
    assert len(calls) == 2
    assert failures(lines) == [("outbox_events cleanup failed: TypeError: bug", "WARNING", False)] * 2


async def test_one_move_never_stops_the_others(worker, lines, monkeypatch):
    async def waiting(session):
        return [SimpleNamespace(id=1), SimpleNamespace(id=2)]

    advanced = []

    async def advance(session, move_id):
        advanced.append(move_id)
        raise TypeError("bug")

    monkeypatch.setattr(move_queue, "waiting_moves", waiting)
    monkeypatch.setattr(moves, "advance", advance)
    await worker.check_moves()
    assert advanced == [1, 2]
    assert failures(lines) == [("move 1: check failed: TypeError: bug", "WARNING", False),
                               ("move 2: check failed: TypeError: bug", "WARNING", False)]


async def test_the_moves_loop_goes_on_after_a_bug(worker, lines, monkeypatch):
    monkeypatch.setattr(settings.moves, "check_interval_seconds", 0)
    calls = []
    monkeypatch.setattr(worker, "check_moves", bug_then_stop(worker, calls))
    async with asyncio.timeout(5):
        await worker._moves_loop()
    assert len(calls) == 2
    assert failures(lines) == [("moves check failed: TypeError: bug", "WARNING", False)] * 2


async def test_the_heartbeat_loop_goes_on_after_a_bug(worker, lines, monkeypatch, tmp_path):
    monkeypatch.setattr(alive, "ALIVE_PATH", tmp_path / "watch-web-worker.alive")
    monkeypatch.setattr(settings.storage.poster, "heartbeat_seconds", 0)
    calls = []
    monkeypatch.setattr(worker, "write_heartbeat", bug_then_stop(worker, calls))
    async with asyncio.timeout(5):
        await worker._heartbeat_loop()
    assert len(calls) == 2
    assert failures(lines) == [("heartbeat failed: TypeError: bug", "WARNING", False)] * 2


class _BrokenSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, *args, **kwargs):
        raise TypeError("bug")


async def test_a_failed_storyboard_enqueue_leaves_the_poster_done(worker, lines):
    """The poster is done either way; the sweep or the next start queues the storyboard"""
    worker.session_maker = _BrokenSession
    await worker._enqueue_storyboard(7)
    assert failures(lines) == [("storyboard enqueue media=7 failed: TypeError: bug", "ERROR", True)]


# ---------------------------------------------------------------- a stop never cancels a task inside a database call
#
# SQLAlchemy invalidates the connection of a task cancelled inside a database call (an exit exception counts as a
# disconnect). On the shared in-memory connection of the tests that is the database itself: the next statement finds
# "no such table" or "no active connection" (seen under whole-suite load in tests/media/test_storyboard_jobs.py). In
# production it costs a pooled connection and stops a sweep or a move half way. So the loops and the lease renewals
# end by themselves, and whoever started them waits.

ROUND_SECONDS = 0.2     # how long the round in flight takes: far above the time the worker needs to stop


def slow_round(entered: asyncio.Event, finished: list, result=None):
    """A round of a loop that is in flight when the stop comes: it finishes only if nobody cancels it"""
    async def work(*args, **kwargs):
        entered.set()
        await asyncio.sleep(ROUND_SECONDS)
        finished.append(True)
        return result
    return work


@pytest.mark.parametrize("loop_name", ["sweep", "moves", "heartbeat", "events"])
async def test_a_stop_lets_the_round_in_flight_of_every_loop_finish(worker, db, monkeypatch, tmp_path, loop_name):
    monkeypatch.setattr(settings.events, "enabled", True)
    monkeypatch.setattr(alive, "ALIVE_PATH", tmp_path / "watch-web-worker.alive")
    entered, finished = asyncio.Event(), []
    if loop_name == "sweep":
        monkeypatch.setattr(uploads, "expire_sessions", slow_round(entered, finished, {"expired": 0, "cleaned": 0}))
    elif loop_name == "moves":
        monkeypatch.setattr(worker, "check_moves", slow_round(entered, finished))
    elif loop_name == "heartbeat":
        monkeypatch.setattr(worker, "write_heartbeat", slow_round(entered, finished))
    else:
        monkeypatch.setattr(events_cleanup, "clean", slow_round(entered, finished, 0))

    run = asyncio.create_task(worker.run())
    await asyncio.wait_for(entered.wait(), timeout=10)
    before = {task for task in asyncio.all_tasks() if task is not asyncio.current_task() and task is not run}
    worker.request_stop()
    await asyncio.wait_for(run, timeout=10)

    assert finished == [True], f"the {loop_name} round in flight was cancelled by the stop"
    assert all(task.done() for task in before), "no task of the worker outlives run()"


async def test_a_loop_that_does_not_end_is_cancelled_after_the_wait_and_awaited(worker, db, monkeypatch, tmp_path):
    """A round stuck for longer than the worker waits (a database that hangs): cancelled then, and run() still
    returns only when the task has ended"""
    monkeypatch.setattr(alive, "ALIVE_PATH", tmp_path / "watch-web-worker.alive")
    monkeypatch.setattr(media_worker, "LOOPS_STOP_SECONDS", 0.05)
    entered, cancelled = asyncio.Event(), []

    async def stuck(*args, **kwargs):
        entered.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(worker, "check_moves", stuck)
    run = asyncio.create_task(worker.run())
    await asyncio.wait_for(entered.wait(), timeout=10)
    worker.request_stop()
    await asyncio.wait_for(run, timeout=10)
    assert cancelled == [True]


@pytest.mark.parametrize("kind", ["poster", "storyboard"])
async def test_a_lease_renewal_in_flight_finishes_when_the_job_ends(worker, monkeypatch, kind):
    monkeypatch.setattr(media_worker, "LEASE_RENEW_MIN_SECONDS", 0.01)
    monkeypatch.setattr(settings.storage.poster, "lease_seconds", 0)
    monkeypatch.setattr(settings.storage.storyboard, "lease_seconds", 0)
    entered, finished = asyncio.Event(), []
    if kind == "poster":
        monkeypatch.setattr(jobs, "renew_lease", slow_round(entered, finished, True))
        keep = worker._renew_lease_loop
    else:
        monkeypatch.setattr(storyboard_jobs, "renew_storyboard_lease", slow_round(entered, finished, True))
        keep = worker._renew_storyboard_lease_loop

    done = asyncio.Event()
    task = asyncio.create_task(keep(1, done))
    await asyncio.wait_for(entered.wait(), timeout=10)
    done.set()
    await asyncio.wait_for(task, timeout=10)
    assert finished == [True], "the renewal in flight was cancelled when the job ended"


async def test_a_poster_job_waits_for_its_lease_renewal_in_flight(worker, db, monkeypatch, tmp_path):
    """The job's work ends while its renewal is inside the database: process() returns after the renewal"""
    monkeypatch.setattr(media_worker, "LEASE_RENEW_MIN_SECONDS", 0.01)
    monkeypatch.setattr(settings.storage.poster, "lease_seconds", 0)
    monkeypatch.setattr(settings.storage.storyboard, "enabled", False)
    post = await make_post(db)
    ids = await make_dictionary(db)
    user = await make_user(db, post_id=post.id)
    observation = await make_observation(db, user, post, ids["signal_type_id"])
    await make_media(db, observation, user, media_type="video", duration_seconds=30, playback_type="video/mp4")
    media = await jobs.claim_next_poster(db, worker.name)
    entered, finished, renewing = asyncio.Event(), [], threading.Event()
    slow = slow_round(entered, finished, True)

    async def renew(*args, **kwargs):
        renewing.set()
        return await slow(*args, **kwargs)

    def extract(source, target) -> None:
        assert renewing.wait(timeout=10), "no renewal started while the job ran"     # the job's thread
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"jpeg")

    monkeypatch.setattr(jobs, "renew_lease", renew)
    worker.extractor = extract
    assert await asyncio.wait_for(worker.process(media), timeout=10) is True
    assert finished and all(finished), "the job returned while its renewal was still in the database, or cancelled it"


async def test_a_failed_lease_renewal_is_tried_again_and_logged_once(worker, monkeypatch, lines):
    """A lost connection or a deadlock at one renewal: the job keeps its renewing (a long storyboard would lose its
    claim otherwise), and the failures of one job are one line"""
    monkeypatch.setattr(media_worker, "LEASE_RENEW_MIN_SECONDS", 0.01)
    monkeypatch.setattr(settings.storage.poster, "lease_seconds", 0)
    calls, done = [], asyncio.Event()

    async def renew(*args, **kwargs) -> bool:
        calls.append(1)
        if len(calls) <= 2:
            raise ConnectionError("lost")
        done.set()
        return True

    monkeypatch.setattr(jobs, "renew_lease", renew)
    await asyncio.wait_for(worker._renew_lease_loop(7, done), timeout=10)
    assert len(calls) == 3, "two failures, then the renewal that worked"
    failed = [record for record in lines if "lease renewal failed" in record["message"]]
    assert [(record["level"].name, record["exception"] is None) for record in failed] == [("WARNING", True)]
    assert "poster job media=7" in failed[0]["message"] and "ConnectionError" in failed[0]["message"]
