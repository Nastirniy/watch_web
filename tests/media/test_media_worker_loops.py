"""The media worker's loops contain whatever one round fails with (CLAUDE.md, Errors: the allowed broad catch of a
worker loop, through utils/containment.py): a bug is one line with its reason at the level of the loop (a traceback
only at ERROR), and the loop goes on to its next round. A dead heartbeat task would restart the container, a dead
sweep stop the sweeps."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from loguru import logger
from sqlmodel import col, select

from app.backend.config import settings
from app.backend.models.idempotency_key import IdempotencyKey
from app.backend.services import idempotency, move_queue, moves
from app.backend.services.events import cleanup as events_cleanup
from app.backend.services.media import storyboard_jobs, uploads
from app.backend.workers import alive, media_worker
from app.backend.workers.media_worker import MediaWorker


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
