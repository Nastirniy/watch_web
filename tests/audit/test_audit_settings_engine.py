"""How the writers read the audit settings (part 6, audit of phase B): on an engine of their own, never a second
connection of the request pool; one read at a time, without a value too; a value kept while it is read again and
when a read fails. The request-level tests run the real read and the real chunk sessions of the export on the file
database (own_settings_engine, separate_connections)."""
import asyncio

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend import database
from app.backend.api.v1 import V1
from app.backend.enums.audit import AuditCategory, AuditEvent
from app.backend.enums.routes import AuditRoutes, TagRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.audit_settings import AuditSetting
from app.backend.services.audit import create_audit_log
from app.backend.services.audit import export as audit_export
from app.backend.services.audit import settings as audit_settings
from app.backend.services.audit.settings import (
    AuditSettings,
    CategorySetting,
    invalidate_audit_settings_cache,
    load_audit_settings,
    prime_audit_settings,
    reset_audit_settings_cache,
    store_audit_settings,
)
from tests.audit.helpers import add_audit_row, make_auditor
from tests.helpers import make_admin

SETTINGS = V1.path(AuditRoutes.SETTINGS)
EXPORT = V1.path(AuditRoutes.EXPORT)
TAGS = V1.path(TagRoutes.CREATE)
READS_OFF = AuditSettings({AuditCategory.READS: CategorySetting(AuditCategory.READS, enabled=False)})
EVERYTHING_ON = AuditSettings({})


class _Reads:
    """A stand-in for the read of the stored settings: counts the calls, waits for release, answers or fails"""

    def __init__(self, answer=EVERYTHING_ON, failure=None) -> None:
        self.calls = 0
        self.answer = answer
        self.failure = failure
        self.release = asyncio.Event()
        self.release.set()
        self.started = asyncio.Event()

    async def __call__(self, session):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure
        return self.answer


def _lost_connection() -> OperationalError:
    return OperationalError("SELECT audit_settings ...", {}, Exception("(2013, 'Lost connection to server')"))


# ---------------------------------------------------------------- the engine

@pytest.mark.separate_connections
@pytest.mark.raw_audit_rows
async def test_a_write_holding_the_only_connection_of_its_pool_reads_the_settings(engine, own_settings_engine):
    """The read takes no second connection of the request pool: with a pool of one, held by the write itself, the
    audit row is written (the read on the request pool waited for the pool timeout and failed the write)"""
    requests = create_async_engine(engine.url, poolclass=AsyncAdaptedQueuePool, pool_size=1, max_overflow=0, pool_timeout=2,
                                   connect_args={"check_same_thread": False, "timeout": 30})
    try:
        async with AsyncSession(requests, expire_on_commit=False) as session:
            await session.exec(select(AuditSetting))        # the request holds its connection
            row = await asyncio.wait_for(
                create_audit_log(session, AuditEvent.TAG_CREATE, params={"tag_name": "Red"}), timeout=10)
            assert row is not None
            await session.commit()
        assert requests.pool.checkedout() == 0
    finally:
        await requests.dispose()


@pytest.mark.separate_connections
async def test_the_settings_engine_has_one_connection_and_gives_it_back(db, own_settings_engine):
    db.add(AuditSetting(category="reads", enabled=False))
    await db.commit()
    assert not (await load_audit_settings(db)).enabled(AuditCategory.READS)
    pool = database.get_audit_settings_engine().pool
    assert (pool.size(), pool.checkedout()) == (1, 0)


def test_the_settings_engine_of_a_process_is_one_connection_without_overflow(monkeypatch):
    """As configured for production (nothing connects here)"""
    monkeypatch.setattr(database, "audit_settings_engine", None)
    engine = database.get_audit_settings_engine()
    assert database.get_audit_settings_engine() is engine
    assert (engine.pool.size(), engine.pool.timeout()) == (1, 5)


# ---------------------------------------------------------------- one read at a time

async def test_writers_without_a_value_wait_for_one_read(db, monkeypatch):
    """The first writes of a process, all at once: one read, every writer gets its answer"""
    reads = _Reads(answer=READS_OFF)
    reads.release.clear()
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    writers = [asyncio.create_task(load_audit_settings(db)) for _ in range(20)]
    await reads.started.wait()
    await asyncio.sleep(0)
    reads.release.set()
    assert await asyncio.gather(*writers) == [READS_OFF] * 20
    assert reads.calls == 1


async def test_writers_keep_the_value_at_hand_while_it_is_read_again(db, monkeypatch):
    """Invalidated or expired: one writer reads, the others go on with the old value and wait for nothing"""
    store_audit_settings(EVERYTHING_ON)
    invalidate_audit_settings_cache()
    reads = _Reads(answer=READS_OFF)
    reads.release.clear()
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    reader = asyncio.create_task(load_audit_settings(db))
    await reads.started.wait()
    assert await asyncio.wait_for(load_audit_settings(db), timeout=1) == EVERYTHING_ON
    reads.release.set()
    assert await reader == READS_OFF
    assert await load_audit_settings(db) == READS_OFF and reads.calls == 1


async def test_a_value_stored_during_a_read_wins(db, monkeypatch):
    """The settings this process committed while an older read was in flight are not replaced by that read"""
    reads = _Reads(answer=EVERYTHING_ON)
    reads.release.clear()
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    reader = asyncio.create_task(load_audit_settings(db))
    await reads.started.wait()
    store_audit_settings(READS_OFF)
    reads.release.set()
    await reader
    assert await load_audit_settings(db) == READS_OFF and reads.calls == 1


async def test_a_failed_read_keeps_the_last_value_and_fails_no_write(db, monkeypatch):
    store_audit_settings(READS_OFF)
    invalidate_audit_settings_cache()
    logged = []
    monkeypatch.setattr(audit_settings._logger, "error", logged.append)
    reads = _Reads(failure=_lost_connection())
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    assert await load_audit_settings(db) == READS_OFF
    assert await load_audit_settings(db) == READS_OFF and reads.calls == 1, "retried after a pause, not at every write"
    clock = audit_settings.time.monotonic()
    monkeypatch.setattr(audit_settings.time, "monotonic", lambda: clock + audit_settings.SETTINGS_RETRY_SECONDS + 1)
    assert await load_audit_settings(db) == READS_OFF and reads.calls == 2
    assert len(logged) == 1, "logged once while it fails"
    # the read works again: the stored value is back
    reads.failure, reads.answer = None, EVERYTHING_ON
    monkeypatch.setattr(audit_settings.time, "monotonic", lambda: clock + 3 * audit_settings.SETTINGS_RETRY_SECONDS)
    assert await load_audit_settings(db) == EVERYTHING_ON


@pytest.mark.raw_audit_rows
async def test_a_failed_first_read_writes_the_row(db, monkeypatch):
    """Without any value every category counts as on: the row is written, never lost to a failed read"""
    monkeypatch.setattr(audit_settings._logger, "error", lambda message: None)
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", _Reads(failure=_lost_connection()))
    assert await create_audit_log(db, AuditEvent.TAG_CREATE, params={"tag_name": "Red"}) is not None
    await db.commit()


async def test_another_failure_of_the_read_is_not_swallowed(db, monkeypatch):
    """Only a failure of the connection or the server is kept from the write; a bug reaches the caller, and the
    writers waiting for that read with it"""
    reads = _Reads(failure=RuntimeError("a bug"))
    reads.release.clear()
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    writers = [asyncio.create_task(load_audit_settings(db)) for _ in range(3)]
    await reads.started.wait()
    await asyncio.sleep(0)
    reads.release.set()
    results = await asyncio.gather(*writers, return_exceptions=True)
    assert [type(result) for result in results] == [RuntimeError] * 3
    # nothing is left behind: the next writer reads again
    reads.failure = None
    assert await load_audit_settings(db) == EVERYTHING_ON


async def test_the_start_primes_the_settings(db, monkeypatch):
    reads = _Reads(answer=READS_OFF)
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    await prime_audit_settings()
    assert await load_audit_settings(db) == READS_OFF and reads.calls == 1
    # a database that does not answer at start stops nothing
    reset_audit_settings_cache()
    monkeypatch.setattr(audit_settings._logger, "error", lambda message: None)
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", _Reads(failure=_lost_connection()))
    await prime_audit_settings()


# ---------------------------------------------------------------- whole requests on the real sessions

async def _codes(session_maker) -> list:
    async with session_maker() as fresh:
        return list((await fresh.exec(select(AuditLog.event).order_by(col(AuditLog.id)))).all())


@pytest.mark.separate_connections
async def test_a_write_request_reads_the_settings_on_their_engine(client, db, headers, session_maker,
                                                                  own_settings_engine):
    """A tag create with the category dictionaries on, then off: the request's write reads the stored settings on
    the settings engine while it holds its own connection and the write lock"""
    h = headers(await make_admin(db))
    reset_audit_settings_cache()
    assert (await client.post(TAGS, json={"name": "Loud"}, headers=h)).status_code == 200
    assert await _codes(session_maker) == ["tag.create"]
    async with session_maker() as other:        # as another process stores it
        other.add(AuditSetting(category="dictionaries", enabled=False))
        await other.commit()
    reset_audit_settings_cache()
    assert (await client.post(TAGS, json={"name": "Quiet"}, headers=h)).status_code == 200
    assert await _codes(session_maker) == ["tag.create"]
    assert database.get_audit_settings_engine().pool.checkedout() == 0
    # through the API the changing process goes by its change at once
    response = await client.patch(SETTINGS, json={"categories": [{"category": "dictionaries", "enabled": True}]},
                                  headers=h)
    assert response.status_code == 200, response.text
    assert (await client.post(TAGS, json={"name": "Loud again"}, headers=h)).status_code == 200
    assert await _codes(session_maker) == ["tag.create", "audit.settings_update", "tag.create"]


@pytest.mark.separate_connections
@pytest.mark.raw_audit_rows
async def test_an_export_request_reads_its_chunks_on_sessions_of_their_own(client, db, headers, session_maker,
                                                                          monkeypatch, own_settings_engine):
    monkeypatch.setattr(audit_export, "EXPORT_CHUNK", 3)
    rows = [await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": f"T{index}"}, resource_id=index)
            for index in range(1, 11)]
    response = await client.get(EXPORT, headers=headers(await make_auditor(db)))
    assert response.status_code == 200, response.text
    lines = response.text.splitlines()
    assert len(lines) == 10 and [f'"id":{row.id}' in line for row, line in zip(reversed(rows), lines, strict=True)] \
        == [True] * 10
    assert (await _codes(session_maker))[-1] == "audit.export"


# ---------------------------------------------------------------- the second audit round

async def test_a_process_that_never_read_them_pauses_after_a_failed_read_too(db, monkeypatch):
    """No value yet and a database that does not answer: one read, then every category counts as on for the pause;
    ten writes are not ten reads, each waiting for the connect timeout with its locks held"""
    monkeypatch.setattr(audit_settings._logger, "error", lambda message: None)
    reads = _Reads(failure=_lost_connection())
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    for _ in range(10):
        assert await load_audit_settings(db) == EVERYTHING_ON
    assert reads.calls == 1
    assert await asyncio.gather(*[load_audit_settings(db) for _ in range(20)]) == [EVERYTHING_ON] * 20
    assert reads.calls == 1
    clock = audit_settings.time.monotonic()
    monkeypatch.setattr(audit_settings.time, "monotonic", lambda: clock + audit_settings.SETTINGS_RETRY_SECONDS + 1)
    assert await load_audit_settings(db) == EVERYTHING_ON and reads.calls == 2
    # the database answers again: the stored settings replace the defaults
    reads.failure, reads.answer = None, READS_OFF
    monkeypatch.setattr(audit_settings.time, "monotonic", lambda: clock + 3 * audit_settings.SETTINGS_RETRY_SECONDS)
    assert await load_audit_settings(db) == READS_OFF and reads.calls == 3


async def test_a_cancelled_caller_does_not_cancel_the_read_of_the_others(db, monkeypatch):
    """The caller that started the read goes away (its client disconnected): the read goes on and the writers
    waiting for it get the settings, never a CancelledError nobody sent them"""
    reads = _Reads(answer=READS_OFF)
    reads.release.clear()
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    leader = asyncio.create_task(load_audit_settings(db))
    await reads.started.wait()
    followers = [asyncio.create_task(load_audit_settings(db)) for _ in range(3)]
    await asyncio.sleep(0)
    leader.cancel()
    await asyncio.sleep(0)
    assert leader.cancelled() or not leader.done()
    reads.release.set()
    assert await asyncio.gather(*followers) == [READS_OFF] * 3
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert not any(follower.cancelled() for follower in followers)
    assert await load_audit_settings(db) == READS_OFF and reads.calls == 1


async def test_a_cancelled_follower_leaves_the_read_and_the_others(db, monkeypatch):
    reads = _Reads(answer=READS_OFF)
    reads.release.clear()
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    leader = asyncio.create_task(load_audit_settings(db))
    await reads.started.wait()
    followers = [asyncio.create_task(load_audit_settings(db)) for _ in range(2)]
    await asyncio.sleep(0)
    followers[0].cancel()
    await asyncio.sleep(0)
    reads.release.set()
    assert await leader == READS_OFF and await followers[1] == READS_OFF and reads.calls == 1


async def test_a_read_that_never_returns_is_given_up(db, monkeypatch):
    """A read behind a metadata lock or on a silent network: after the read timeout the writers go on, with the
    last value or, without one, every category on; the next read starts after the pause"""
    monkeypatch.setattr(audit_settings._logger, "error", lambda message: None)
    monkeypatch.setattr(audit_settings, "SETTINGS_READ_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(audit_settings, "SETTINGS_RETRY_SECONDS", 0.2)
    reads = _Reads(answer=READS_OFF)
    reads.release.clear()                   # never released: the read hangs
    monkeypatch.setattr(audit_settings, "fetch_audit_settings", reads)
    # without a value: the first writer and the ones waiting with it get the defaults, none of them an error
    results = await asyncio.wait_for(asyncio.gather(*[load_audit_settings(db) for _ in range(5)]), timeout=5)
    assert results == [EVERYTHING_ON] * 5 and reads.calls == 1
    assert await load_audit_settings(db) == EVERYTHING_ON and reads.calls == 1, "within the pause: no new read"
    # the pause over (a real wait: a patched clock would stop the timers of the event loop too)
    await asyncio.sleep(0.25)
    assert await asyncio.wait_for(load_audit_settings(db), timeout=5) == EVERYTHING_ON and reads.calls == 2
    # with a value: it stays
    store_audit_settings(READS_OFF)
    invalidate_audit_settings_cache()
    assert await asyncio.wait_for(load_audit_settings(db), timeout=5) == READS_OFF and reads.calls == 3
