"""The maximum lifetime of a stream (events.max_stream_seconds, load test 13): a stream ends cleanly with close
lifetime and a short retry, the reconnect with its position loses nothing, the ends of streams opened together are
spread, and a response whose writes never return is given up after the lifetime and a grace"""
import asyncio
import random
import time
from collections.abc import AsyncIterator

import pydantic
import pytest

from app.backend.api.shared.event_stream import EventStreamResponse
from app.backend.auth.tree.scope import ROOT
from app.backend.config import EventsConfig, settings
from app.backend.enums.events import EventType, StreamCloseReason
from app.backend.enums.general import Permissions as P
from app.backend.services.events import publish
from app.backend.services.events.connection import CLOSE_GRACE_SECONDS
from app.backend.services.events.hub import (
    LIFETIME_JITTER,
    LIFETIME_RETRY_MAX_MS,
    LIFETIME_RETRY_MIN_MS,
    EventHub,
    stream_lifetime,
)
from tests.events.helpers import TextRenderer, make_auth_context, make_grant, queued_messages


@pytest.fixture
def events_on(monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)


class Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


async def hub_with(engine, clock: Clock, draws, **overrides) -> EventHub:
    """A hub on a clock of the test whose lifetime draws come from draws (a callable of [0, 1))"""
    config = EventsConfig(**{"enabled": True, **overrides})
    hub = EventHub(engine, TextRenderer(), config, workers=4, clock=clock, lifetime_random=draws)
    await hub.start(run_tasks=False)
    return hub


def far_ahead() -> float:
    """A token that outlives every lifetime here (POSIX seconds; the hub's wall clock is the real one)"""
    return time.time() + 86400


def test_the_setting_defaults_to_ten_minutes_and_refuses_less_than_a_minute():
    assert EventsConfig().max_stream_seconds == 600
    with pytest.raises(pydantic.ValidationError):
        EventsConfig(max_stream_seconds=59)
    with pytest.raises(pydantic.ValidationError):
        EventsConfig(max_stream_seconds=0)


def test_the_lifetime_is_at_most_the_setting_and_at_least_ten_percent_below_it():
    assert LIFETIME_JITTER == 0.1
    assert stream_lifetime(600, 0.0) == 600
    assert stream_lifetime(600, 0.5) == 570
    assert stream_lifetime(600, 0.999999) > 540


async def test_a_stream_older_than_its_lifetime_ends_with_close_lifetime_and_a_short_retry(engine, events_on):
    clock = Clock()
    hub = await hub_with(engine, clock, lambda: 0.0, max_stream_seconds=600)
    connection = hub.attach(make_auth_context(1, make_grant(ROOT, P.POST_VIEW)), far_ahead(), None)
    clock.now += 599
    await hub.beat()
    assert connection.open, "not yet"
    clock.now += 1
    await hub.beat()
    assert connection.closing is StreamCloseReason.LIFETIME
    position, retry, event, data = queued_messages(connection)[-1]
    assert (event, data) == ("close", {"reason": "lifetime"}) and position == hub.position
    assert LIFETIME_RETRY_MIN_MS <= int(retry) <= LIFETIME_RETRY_MAX_MS
    chunks = [chunk async for chunk in connection.frames()]
    assert len(chunks) == 1 and connection not in hub.connections, "the response ends after the close"


async def test_an_expired_token_is_told_before_the_lifetime(engine, events_on):
    """Both due in the same beat: token_expired (refresh, then reconnect) says more than lifetime"""
    clock = Clock()
    hub = await hub_with(engine, clock, lambda: 0.0, max_stream_seconds=60)
    connection = hub.attach(make_auth_context(1), time.time() - 1, None)
    clock.now += 61
    await hub.beat()
    assert connection.closing is StreamCloseReason.TOKEN_EXPIRED


async def test_a_reconnect_with_the_last_position_replays_what_happened_in_between(engine, db, events_on):
    clock = Clock()
    hub = await hub_with(engine, clock, lambda: 0.0, max_stream_seconds=600)
    holder = make_auth_context(1, make_grant(ROOT, P.POST_VIEW))
    first = hub.attach(holder, far_ahead(), None)
    publish(db, EventType.SCOPE_CHANGED, scope=ROOT, permission=P.POST_VIEW)
    await db.commit()
    await hub.tick()
    seen_live = [data["id"] for _, _, event, data in queued_messages(first) if event == "scope.changed"]
    clock.now += 600
    await hub.beat()
    position = queued_messages(first)[-1][0]
    assert [chunk async for chunk in first.frames()], "the close block went out"
    # between the close and the reconnect
    for _ in range(2):
        publish(db, EventType.SCOPE_CHANGED, scope=ROOT, permission=P.POST_VIEW)
    await db.commit()
    await hub.tick()
    again = hub.attach(holder, far_ahead(), str(position))
    messages = queued_messages(again)
    replayed = [data["id"] for _, _, event, data in messages if event == "scope.changed"]
    assert [event for _, _, event, _ in messages] == ["ready", "scope.changed", "scope.changed"], "no reload"
    assert len(replayed) == 2 and not set(replayed) & set(seen_live), "what it missed, nothing twice"
    assert again.open


async def test_the_jitter_spreads_100_streams_opened_together(engine, events_on):
    """100 streams attached in the same second end over the last 10 percent of the lifetime, never together. The
    draws are injected: an even spread over [0, 1), the worst case for nothing but the test's reading"""
    draws = iter([index / 100 for index in range(100)])
    clock = Clock()
    hub = await hub_with(engine, clock, lambda: next(draws), max_stream_seconds=600)
    opened = clock.now
    connections = [hub.attach(make_auth_context(user_id), far_ahead(), None) for user_id in range(1, 101)]
    ended_per_beat = []
    for second in range(530, 602):
        clock.now = opened + second
        before = sum(1 for connection in connections if connection.open)
        await hub.beat()
        ended = before - sum(1 for connection in connections if connection.open)
        ended_per_beat.append(ended)
        assert ended == 0 or 540 <= second <= 600, f"{ended} ended at {second} s"
    assert sum(ended_per_beat) == 100, "every one ended by the limit"
    assert max(ended_per_beat) <= 2, f"at most 2 in one second, got {max(ended_per_beat)}"


async def test_the_jitter_of_a_seeded_source_stays_in_bounds_and_spreads(engine, events_on):
    clock = Clock()
    hub = await hub_with(engine, clock, random.Random(2026).random, max_stream_seconds=600)
    connections = [hub.attach(make_auth_context(user_id), far_ahead(), None) for user_id in range(1, 101)]
    lifetimes = sorted(connection.ends_at - clock.now for connection in connections)
    assert 540 < lifetimes[0] and lifetimes[-1] <= 600
    assert lifetimes[-1] - lifetimes[0] > 50
    assert max(sum(1 for value in lifetimes if start <= value < start + 10) for start in range(540, 600)) < 40


async def test_the_response_is_given_up_after_its_lifetime_and_the_grace(engine, events_on):
    clock = Clock()
    hub = await hub_with(engine, clock, lambda: 0.5, max_stream_seconds=600)
    connection = hub.attach(make_auth_context(1), far_ahead(), None)
    assert connection.give_up_after == 570 + CLOSE_GRACE_SECONDS


async def test_a_response_whose_write_never_returns_ends_at_its_deadline():
    """A client that stopped reading (HTTP/2 flow control, load test 13): the write blocks and the close block never
    goes out. The response gives up at its deadline and the body generator is closed"""
    closed = []

    async def frames() -> AsyncIterator[bytes]:
        try:
            while True:
                yield b"data: x\n\n"
        finally:
            closed.append(True)

    sent = []

    async def send(message):
        sent.append(message["type"])
        if message["type"] == "http.response.body":
            await asyncio.Event().wait()            # the write never returns

    async def receive():
        await asyncio.Event().wait()                # the client never disconnects
        return {"type": "http.disconnect"}

    response = EventStreamResponse(frames(), give_up_after=0.05)
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}}
    async with asyncio.timeout(5):
        await response(scope, receive, send)
    assert sent == ["http.response.start", "http.response.body"] and closed == [True]


async def test_a_response_that_ends_by_itself_is_not_given_up():
    async def frames() -> AsyncIterator[bytes]:
        yield b"data: x\n\n"

    sent = []

    async def send(message):
        sent.append((message["type"], message.get("more_body")))

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    response = EventStreamResponse(frames(), give_up_after=5)
    await response({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}}, receive, send)
    assert sent[-1] == ("http.response.body", False), "the response completed"
