"""The hub start never stops the API, whatever it fails with (CLAUDE.md, Real-time events; the allowed broad catches
of utils/containment.py): a bug in make_hub is a failed start that is retried, a bug in the down row's probe is one
debug line, at start and at stop."""
import asyncio

import pytest
from loguru import logger

from app.backend.services.events.starter import HubStarter


class FakeHub:
    async def stop(self):
        pass


@pytest.fixture
def records():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record), level="DEBUG", format="{message}")
    yield captured
    logger.remove(sink)


async def _no_wait(seconds):
    await asyncio.sleep(0)


async def test_a_bug_in_the_start_is_a_failed_start_and_is_retried(db, session_maker, records):
    hub, calls, started = FakeHub(), [], []
    running = asyncio.Event()

    async def make_hub():
        calls.append(1)
        if len(calls) == 1:
            raise TypeError("bug")
        return hub

    async def sessions():
        return session_maker

    def on_started(started_hub):
        started.append(started_hub)
        running.set()

    starter = HubStarter(make_hub, on_started, sessions, sleep=_no_wait)
    assert await starter.start() is None, "the API start goes on without a hub"
    async with asyncio.timeout(5.0):
        await running.wait()
    assert started == [hub] and len(calls) == 2
    failed = [record for record in records if "failed to start" in record["message"]]
    assert [(record["level"].name, type(record["exception"].value).__name__) for record in failed] == [
        ("ERROR", "TypeError")]
    await starter.stop()


async def test_a_bug_in_the_down_row_never_stops_the_start_nor_the_stop(records):
    async def make_hub():
        raise RuntimeError("no database")

    async def sessions():
        raise TypeError("bug")

    forever = asyncio.Event()

    async def sleep(seconds):
        await forever.wait()

    starter = HubStarter(make_hub, lambda hub: None, sessions, sleep=sleep)
    assert await starter.start() is None
    await starter.stop()
    probes = [(record["message"], record["level"].name, record["exception"] is not None)
              for record in records if record["message"].startswith("Event hub starter")]
    assert probes == [("Event hub starter: the down row was not written: TypeError: bug", "DEBUG", False),
                      ("Event hub starter: the down row was not removed: TypeError: bug", "DEBUG", False)]
