"""The purge of the audit log (part 6, task 9): by category and age only, in the audit-purge tool service, never by a
route. Rows are written to an archive file first (services/audit/archive.py), removed in batches, each the first
statement of its own transaction, and recorded by one audit.purge row written with the first batch."""
import gzip
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import event as sa_event
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.cli import audit as audit_cli
from app.backend.config import AuditConfig, settings
from app.backend.enums.audit import AuditCategory, AuditEvent
from app.backend.enums.errors import ErrorCode
from app.backend.enums.routes import AuditRoutes
from app.backend.errors.coded import CodedError
from app.backend.models.audit import AuditLog
from app.backend.models.audit_settings import AuditSetting
from app.backend.services.audit import retention
from app.backend.services.audit.archive import (
    FORMAT_VERSION,
    MANIFEST_FILE,
    ROWS_FILE,
    list_archives,
    read_archive,
    verify_archive,
)
from app.backend.services.audit.retention import PurgeRefused, purge, purge_lock, run_retention
from app.backend.utils.alembic_history import code_head
from tests.audit.helpers import add_audit_row
from tests.helpers import make_admin
from tests.migration_helpers import set_database_revision

pytestmark = pytest.mark.raw_audit_rows      # rows written by hand (tests/conftest.py events_follow_audit)

NOW = datetime(2026, 12, 10, 4, 15, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=400)


def _cfg(tmp_path, **values) -> AuditConfig:
    return AuditConfig(archive_dir=str(tmp_path / "archive"), **values)


async def _old_rows(db, count: int, event: AuditEvent = AuditEvent.SEARCH_TAGS, age_days: int = 400) -> list:
    rows = []
    for index in range(count):
        rows.append(await add_audit_row(
            db, event, {"result_count": index} if event is AuditEvent.SEARCH_TAGS else None, user_id=7,
            ip_address="10.0.0.9", request_id="ab" * 16, new_values={"params": {"q": f"x{index}"}},
            created_at=NOW - timedelta(days=age_days, minutes=index)))
    return rows


async def _ids(session_maker, *conditions) -> list:
    async with session_maker() as fresh:
        return list((await fresh.exec(select(AuditLog.id).where(*conditions).order_by(col(AuditLog.id)))).all())


async def _purge_rows(session_maker) -> list:
    async with session_maker() as fresh:
        return list((await fresh.exec(select(AuditLog).where(
            col(AuditLog.event) == AuditEvent.AUDIT_PURGE.code).order_by(col(AuditLog.id)))).all())


def _archives(cfg: AuditConfig) -> list:
    return list_archives(cfg.archive_dir)


def _folders(cfg: AuditConfig) -> list:
    """Everything in the archive directory, unfinished folders included"""
    return sorted(os.listdir(cfg.archive_dir)) if os.path.isdir(cfg.archive_dir) else []


def _file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# ---------------------------------------------------------------- what a purge removes

async def test_dry_run_counts_only(db, engine, session_maker, tmp_path):
    rows = await _old_rows(db, 4)
    cfg = _cfg(tmp_path)
    result = await purge(engine, cfg, AuditCategory.READS, 365, dry_run=True, now=NOW)
    assert (result.count, result.remaining, result.dry_run) == (4, 0, True)
    assert result.archive_name is None and result.archive_sha256 is None
    assert await _ids(session_maker) == [row.id for row in rows]
    assert _folders(cfg) == []


async def test_a_purge_archives_exactly_the_rows_it_removes(db, engine, session_maker, tmp_path):
    old = await _old_rows(db, 5)
    young = await add_audit_row(db, AuditEvent.SEARCH_TAGS, {"result_count": 1},
                                created_at=NOW - timedelta(days=364))
    other = await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Red"}, created_at=OLD)
    no_category = await add_audit_row(db, None, action="create", resource_type="thing", created_at=OLD)
    async with session_maker() as fresh:
        before = {row.id: row.model_dump(mode="json") for row in (await fresh.exec(select(AuditLog))).all()}
    cfg = _cfg(tmp_path)

    result = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)

    assert (result.count, result.remaining, result.dry_run) == (5, 0, False)
    assert (result.min_id, result.max_id) == (old[0].id, old[-1].id)
    (purge_row,) = await _purge_rows(session_maker)
    assert await _ids(session_maker) == [young.id, other.id, no_category.id, purge_row.id]

    (manifest,) = _archives(cfg)
    folder = os.path.join(cfg.archive_dir, manifest.name)
    assert manifest.name == result.archive_name == "20261210T041500Z-reads"
    assert sorted(os.listdir(folder)) == [MANIFEST_FILE, ROWS_FILE]
    # the file holds every column of every removed row, as stored
    archived = list(read_archive(folder))
    assert [row["id"] for row in archived] == [row.id for row in old]
    for row in archived:
        stored = before[row["id"]]
        assert set(row) == set(stored)
        assert {k: v for k, v in row.items() if k != "created_at"} == \
            {k: v for k, v in stored.items() if k != "created_at"}
        assert datetime.fromisoformat(row["created_at"]) == datetime.fromisoformat(stored["created_at"])
        assert row["created_at"].endswith("+00:00")
    assert archived[0]["ip_address"] == "10.0.0.9" and archived[0]["new_values"] == {"params": {"q": "x0"}}
    # the manifest names what the file holds and its hash
    digest = _file_sha256(os.path.join(folder, ROWS_FILE))
    assert manifest.sha256 == result.archive_sha256 == digest
    assert (manifest.category, manifest.row_count, manifest.min_id, manifest.max_id) == \
        ("reads", 5, old[0].id, old[-1].id)
    assert manifest.cutoff == "2025-12-10T04:15:00+00:00"
    assert verify_archive(folder)
    with gzip.open(os.path.join(folder, ROWS_FILE), "rt", encoding="utf-8") as f:
        assert len(f.readlines()) == 5

    # the purge row is the record: category audit, no actor, the manifest's values
    assert purge_row.category == "audit" and purge_row.user_id is None and purge_row.scope_key is None
    assert purge_row.params == {
        "category_name": "reads", "older_than_days": 365, "cutoff": manifest.cutoff, "row_count": 5,
        "min_id": old[0].id, "max_id": old[-1].id, "archive_name": manifest.name, "archive_sha256": digest,
        "via": "cli"}


async def test_nothing_to_purge_writes_nothing(db, engine, session_maker, tmp_path):
    await add_audit_row(db, AuditEvent.SEARCH_TAGS, {"result_count": 1}, created_at=NOW - timedelta(days=10))
    cfg = _cfg(tmp_path)
    result = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)
    assert (result.count, result.archive_name) == (0, None)
    assert _archives(cfg) == [] and await _purge_rows(session_maker) == []


async def test_rows_are_removed_in_batches_each_the_first_statement_of_its_transaction(db, engine, session_maker,
                                                                                      tmp_path):
    rows = await _old_rows(db, 10)
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())

    def committed(conn):
        statements.append("COMMIT")

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    sa_event.listen(engine.sync_engine, "commit", committed)
    try:
        result = await purge(engine, _cfg(tmp_path, purge_batch_size=3), AuditCategory.READS, 365, now=NOW)
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
        sa_event.remove(engine.sync_engine, "commit", committed)
    assert result.count == 10
    assert statements.count("DELETE") == 4
    for index, statement in enumerate(statements):
        if statement == "DELETE":
            assert index == 0 or statements[index - 1] == "COMMIT", "a DELETE after a read in one transaction (1020)"
    # the purge row goes with the first batch (no row is ever removed without its record) and every later batch
    # moves it on after its DELETE
    first = statements.index("DELETE")
    assert statements[first:] == ["DELETE", "INSERT", "COMMIT"] + ["DELETE", "UPDATE", "COMMIT"] * 3
    assert await _ids(session_maker, col(AuditLog.category) == "reads") == []
    (purge_row,) = await _purge_rows(session_maker)
    assert (purge_row.params["row_count"], purge_row.params["min_id"], purge_row.params["max_id"]) == \
        (10, rows[0].id, rows[-1].id)


async def test_a_crash_in_the_delete_loop_loses_nothing_and_a_rerun_finishes(db, engine, session_maker, tmp_path,
                                                                           monkeypatch):
    rows = await _old_rows(db, 10)
    cfg = _cfg(tmp_path, purge_batch_size=3)
    real = retention._delete_batch
    calls = []

    async def failing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("the tool was killed")
        return await real(*args, **kwargs)

    monkeypatch.setattr(retention, "_delete_batch", failing)
    with pytest.raises(RuntimeError, match="killed"):
        await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)
    monkeypatch.setattr(retention, "_delete_batch", real)

    # the archive was complete before the first delete; one batch is gone, its record is written
    (first,) = _archives(cfg)
    assert first.row_count == 10
    left = await _ids(session_maker, col(AuditLog.category) == "reads")
    assert left == [row.id for row in rows[3:]]
    # the record says what is gone, not what the archive holds: no row it names is still stored
    (record,) = await _purge_rows(session_maker)
    assert (record.params["row_count"], record.params["min_id"], record.params["max_id"]) == \
        (3, rows[0].id, rows[2].id)
    assert (record.params["archive_name"], record.params["archive_sha256"]) == (first.name, first.sha256)

    again = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW + timedelta(minutes=5))
    assert again.count == 7
    archives = _archives(cfg)
    assert [manifest.row_count for manifest in archives] == [10, 7]
    in_files = {row["id"] for manifest in archives
                for row in read_archive(os.path.join(cfg.archive_dir, manifest.name))}
    assert in_files == {row.id for row in rows}, "every removed row is in a file"
    assert await _ids(session_maker, col(AuditLog.category) == "reads") == []
    assert len(await _purge_rows(session_maker)) == 2
    # a rerun in the same second gets a folder of its own
    assert len({manifest.name for manifest in archives}) == 2


async def test_one_run_takes_at_most_max_rows_oldest_ids_first(db, engine, session_maker, tmp_path):
    rows = await _old_rows(db, 7)
    cfg = _cfg(tmp_path, purge_max_rows=3, purge_batch_size=2)
    first = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)
    assert (first.count, first.remaining) == (3, 4)
    assert (first.min_id, first.max_id) == (rows[0].id, rows[2].id)
    assert await _ids(session_maker, col(AuditLog.category) == "reads") == [row.id for row in rows[3:]]
    second = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW + timedelta(seconds=1))
    third = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW + timedelta(seconds=2))
    assert (second.count, second.remaining, third.count, third.remaining) == (3, 1, 1, 0)


async def test_purge_rows_are_never_purged(db, engine, session_maker, tmp_path):
    """The record of a removal is not removed: a purge of the category audit leaves every audit.purge row"""
    await _old_rows(db, 2, age_days=1000)
    cfg = _cfg(tmp_path)
    await purge(engine, cfg, AuditCategory.READS, 365, now=NOW - timedelta(days=500))
    (record,) = await _purge_rows(session_maker)
    old_setting = await add_audit_row(db, AuditEvent.AUDIT_SETTINGS_UPDATE, {"category_names": ["reads"]},
                                      created_at=OLD)
    async with session_maker() as fresh:       # make the purge row old enough to be taken
        stored = await fresh.get(AuditLog, record.id)
        stored.created_at = OLD
        await fresh.commit()

    result = await purge(engine, cfg, AuditCategory.AUDIT, 365, now=NOW)
    assert result.count == 1 and (result.min_id, result.max_id) == (old_setting.id, old_setting.id)
    assert [row.id for row in await _purge_rows(session_maker)][0] == record.id
    assert len(await _purge_rows(session_maker)) == 2


# ---------------------------------------------------------------- refusals

async def test_a_purge_below_the_minimum_age_is_refused(db, engine, tmp_path):
    await _old_rows(db, 1)
    cfg = _cfg(tmp_path)
    assert cfg.min_purge_age_days == 180
    for category in AuditCategory:              # one minimum for every category
        with pytest.raises(CodedError) as refused:
            await purge(engine, cfg, category, 179, now=NOW)
        assert refused.value.code is ErrorCode.AUDIT_PURGE_TOO_RECENT
        assert refused.value.params == {"category_name": category.value, "min_days": 180}
    with pytest.raises(CodedError):
        await purge(engine, cfg, AuditCategory.READS, 179, dry_run=True, now=NOW)
    assert (await purge(engine, cfg, AuditCategory.READS, 180, now=NOW)).count == 1
    lower = _cfg(tmp_path, min_purge_age_days=30)
    assert (await purge(engine, lower, AuditCategory.READS, 30, dry_run=True, now=NOW)).count == 0


async def test_without_an_archive_directory_nothing_is_removed(db, engine, session_maker):
    rows = await _old_rows(db, 2)
    with pytest.raises(PurgeRefused) as refused:
        await purge(engine, AuditConfig(), AuditCategory.READS, 365, now=NOW)
    assert refused.value.code == "archive_not_configured"
    assert await _ids(session_maker) == [row.id for row in rows]
    # a dry run needs none
    assert (await purge(engine, AuditConfig(), AuditCategory.READS, 365, dry_run=True, now=NOW)).count == 2


async def test_a_second_purge_while_one_runs_is_refused(db, engine, session_maker, tmp_path):
    rows = await _old_rows(db, 2)
    cfg = _cfg(tmp_path)
    async with purge_lock(engine):
        with pytest.raises(PurgeRefused) as refused:
            await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)
        assert refused.value.code == "running"
        with pytest.raises(PurgeRefused):
            await run_retention(engine, cfg, now=NOW)
    assert await _ids(session_maker) == [row.id for row in rows] and _folders(cfg) == []
    assert (await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)).count == 2      # released


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
async def test_archive_files_are_for_the_tool_user_only(db, engine, tmp_path):
    await _old_rows(db, 1)
    cfg = _cfg(tmp_path)
    result = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)
    folder = os.path.join(cfg.archive_dir, result.archive_name)
    assert os.stat(folder).st_mode & 0o777 == 0o700
    for name in (ROWS_FILE, MANIFEST_FILE):
        assert os.stat(os.path.join(folder, name)).st_mode & 0o777 == 0o600


async def test_a_changed_archive_does_not_verify(db, engine, tmp_path):
    await _old_rows(db, 3)
    cfg = _cfg(tmp_path)
    result = await purge(engine, cfg, AuditCategory.READS, 365, now=NOW)
    folder = os.path.join(cfg.archive_dir, result.archive_name)
    assert verify_archive(folder)
    with gzip.open(os.path.join(folder, ROWS_FILE), "wt", encoding="utf-8") as f:
        f.write(json.dumps({"id": 1}) + "\n")
    assert not verify_archive(folder)
    # a folder that was never finished is no archive
    os.mkdir(os.path.join(cfg.archive_dir, ".tmp-20261210T041500Z-reads"))
    assert [manifest.name for manifest in _archives(cfg)] == [result.archive_name]


# ---------------------------------------------------------------- retention

async def test_retention_purges_only_categories_with_a_retention(db, engine, session_maker, tmp_path):
    reads = await _old_rows(db, 3)
    tags = await _old_rows(db, 2, AuditEvent.TAG_CREATE)
    db.add(AuditSetting(category="reads", enabled=True, retention_days=365))
    db.add(AuditSetting(category="dictionaries", enabled=False, retention_days=None))
    db.add(AuditSetting(category="data", enabled=True, retention_days=365))       # nothing that old
    await db.commit()
    cfg = _cfg(tmp_path, purge_max_rows=2)

    outcomes = await run_retention(engine, cfg, now=NOW)

    by_category = {outcome.category: outcome for outcome in outcomes}
    assert set(by_category) == {AuditCategory.READS, AuditCategory.DATA}
    assert (by_category[AuditCategory.READS].count, by_category[AuditCategory.READS].refused) == (3, None)
    assert by_category[AuditCategory.DATA].count == 0
    # more than max_rows: the run repeats until nothing is left, one archive per round
    assert [manifest.row_count for manifest in _archives(cfg)] == [2, 1]
    assert await _ids(session_maker, col(AuditLog.category) == "reads") == []
    assert await _ids(session_maker, col(AuditLog.category) == "dictionaries") == [row.id for row in tags]
    assert [row.params["via"] for row in await _purge_rows(session_maker)] == ["retention", "retention"]
    assert reads


async def test_retention_refuses_a_stored_retention_below_the_minimum(db, engine, session_maker, tmp_path):
    """The minimum was raised after the retention was stored: the category is refused, the others run"""
    reads = await _old_rows(db, 2, age_days=100)
    await _old_rows(db, 1, AuditEvent.TAG_CREATE)
    db.add(AuditSetting(category="reads", enabled=True, retention_days=90))
    db.add(AuditSetting(category="dictionaries", enabled=True, retention_days=365))
    await db.commit()
    outcomes = await run_retention(engine, _cfg(tmp_path), now=NOW)
    by_category = {outcome.category: outcome for outcome in outcomes}
    assert by_category[AuditCategory.READS].refused == "audit_purge_too_recent"
    assert by_category[AuditCategory.READS].count == 0
    assert by_category[AuditCategory.DICTIONARIES].count == 1
    assert await _ids(session_maker, col(AuditLog.category) == "reads") == [row.id for row in reads]


def test_an_archive_written_before_aware_datetimes_is_still_read(tmp_path):
    """sqlmodel 0.0.47 archives created_at with +00:00; an older archive has no offset: both read, FORMAT_VERSION stays"""
    folder = tmp_path / "20251101T000000Z-reads"
    folder.mkdir()
    rows = [{"id": 7, "created_at": "2025-11-05T04:15:00"}, {"id": 9, "created_at": "2025-11-05T04:15:00+00:00"}]
    with gzip.open(folder / ROWS_FILE, "wt", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    digest = _file_sha256(str(folder / ROWS_FILE))
    (folder / MANIFEST_FILE).write_text(json.dumps({
        "format_version": FORMAT_VERSION, "name": folder.name, "category": "reads", "cutoff": "2025-11-06T00:00:00",
        "row_count": 2, "min_id": 7, "max_id": 9, "file": ROWS_FILE, "size_bytes": (folder / ROWS_FILE).stat().st_size,
        "sha256": digest, "schema_revision": None, "created_at": "2025-11-01T00:00:00"}), encoding="utf-8")
    assert verify_archive(folder)
    assert [row["id"] for row in read_archive(folder)] == [7, 9]
    assert [m.name for m in list_archives(tmp_path)] == [folder.name]


@pytest.mark.asyncio
async def test_retention_dry_run_removes_nothing(db, engine, session_maker, tmp_path):
    rows = await _old_rows(db, 3)
    db.add(AuditSetting(category="reads", enabled=True, retention_days=365))
    await db.commit()
    cfg = _cfg(tmp_path)
    (outcome,) = await run_retention(engine, cfg, dry_run=True, now=NOW)
    assert outcome.count == 3 and await _ids(session_maker) == [row.id for row in rows] and _archives(cfg) == []


# ---------------------------------------------------------------- the command line

@pytest_asyncio.fixture
async def cli(engine, tmp_path, monkeypatch):
    """cli/audit.py on the engine of the test, at the head of this code, with an archive directory"""
    await set_database_revision(engine, code_head())

    async def get_engine():
        return engine

    async def close_db():
        return None

    monkeypatch.setattr(audit_cli, "get_engine", get_engine)
    monkeypatch.setattr(audit_cli, "close_db", close_db)
    monkeypatch.setattr(audit_cli, "_now", lambda: NOW)
    monkeypatch.setattr(settings.audit, "archive_dir", str(tmp_path / "archive"))
    return audit_cli


async def test_cli_purge_and_list_and_verify(db, session_maker, cli, capsys):
    await _old_rows(db, 3)
    assert await cli.run(["purge", "--category", "reads", "--older-than-days", "365", "--dry-run"]) == 0
    assert "would remove 3" in capsys.readouterr().out
    assert await cli.run(["purge", "--category", "reads", "--older-than-days", "365"]) == 0
    out = capsys.readouterr().out
    assert "removed 3" in out and "20261210T041500Z-reads" in out
    assert await cli.run(["list", "--json"]) == 0
    (listed,) = json.loads(capsys.readouterr().out)
    assert listed["name"] == "20261210T041500Z-reads" and listed["row_count"] == 3
    assert await cli.run(["verify", "20261210T041500Z-reads"]) == 0
    assert await cli.run(["verify", "nothing"]) == audit_cli.EXIT_FAILED
    assert [row.params["via"] for row in await _purge_rows(session_maker)] == ["cli"]


async def test_cli_refusals_have_their_exit_codes(db, cli, capsys, monkeypatch):
    await _old_rows(db, 1)
    assert await cli.run(["purge", "--category", "reads", "--older-than-days", "10"]) == audit_cli.EXIT_REFUSED
    assert "audit_purge_too_recent" in capsys.readouterr().err
    monkeypatch.setattr(settings.audit, "archive_dir", "")
    assert await cli.run(["retention"]) == audit_cli.EXIT_USAGE
    assert "MYSETTINGS_AUDIT__ARCHIVE_DIR" in capsys.readouterr().err
    assert await cli.run(["purge", "--category", "reads", "--older-than-days", "365"]) == audit_cli.EXIT_USAGE


async def test_cli_retention_reports_every_category_and_fails_on_a_refusal(db, cli, capsys):
    await _old_rows(db, 2)
    db.add(AuditSetting(category="reads", enabled=True, retention_days=365))
    await db.commit()
    assert await cli.run(["retention"]) == 0
    assert "reads: removed 2" in capsys.readouterr().out
    db.add(AuditSetting(category="data", enabled=True, retention_days=5))
    await db.commit()
    assert await cli.run(["retention"]) == audit_cli.EXIT_REFUSED
    captured = capsys.readouterr()
    assert "data: refused (audit_purge_too_recent" in captured.err


@pytest.mark.skipif(os.name == "nt", reason="POSIX users")
async def test_cli_refuses_to_write_as_root(db, cli, capsys, monkeypatch):
    await _old_rows(db, 1)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert await cli.run(["purge", "--category", "reads", "--older-than-days", "365"]) == audit_cli.EXIT_REFUSED
    assert "root" in capsys.readouterr().err
    assert await cli.run(["purge", "--category", "reads", "--older-than-days", "365", "--dry-run"]) == 0


# ---------------------------------------------------------------- no route removes a row

async def test_the_api_has_no_purge_route_and_no_delete_permission(client, db, headers):
    from app.backend.enums.general import Permissions

    assert not hasattr(AuditRoutes, "PURGE")
    assert "audit.delete" not in {permission.value for permission in Permissions}
    h = headers(await make_admin(db))
    base = V1.path(AuditRoutes.ROOT)
    assert (await client.post(base + "purge", headers=h)).status_code in (404, 405)
    row = await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Red"})
    assert (await client.delete(V1.path(AuditRoutes.ENTRY_BY_ID, audit_id=row.id), headers=h)).status_code == 405


@pytest.mark.parametrize("command", [["retention"], ["retention", "--dry-run"],
                                     ["purge", "--category", "reads", "--older-than-days", "365"]])
@pytest.mark.parametrize("revision", ["999_future", "039_user_home_group"])
async def test_cli_removes_nothing_on_a_schema_that_is_not_its_release(db, engine, session_maker, cli, capsys,
                                                                      command, revision):
    """After a rollback by tag the database is at a newer schema: a column this code does not know would be left out
    of the archive and deleted. Behind its code (the api has not migrated yet) it waits too."""
    await _old_rows(db, 3)
    db.add(AuditSetting(category="reads", enabled=True, retention_days=365))
    await db.commit()
    await set_database_revision(engine, revision)
    assert await cli.run(command) == audit_cli.EXIT_REFUSED
    err = capsys.readouterr().err
    assert err.startswith("SCHEMA CHECK FAILED (audit-purge): the database is at " + revision) and err.count("\n") == 1
    async with session_maker() as fresh:
        assert len((await fresh.exec(select(AuditLog.id))).all()) == 3
    assert await cli.run(["list"]) == 0 and "no archives" in capsys.readouterr().out


async def test_the_purge_row_moved_on_by_a_batch_passes_the_rule_of_every_params_write(db, engine, tmp_path,
                                                                                    monkeypatch):
    """The later batches update the params of the purge row: through the writer's rule (declared params only), as
    the row itself was written"""
    from app.backend.services.audit import writer
    with pytest.raises(TypeError, match="missing"):
        writer.stored_params(AuditEvent.AUDIT_PURGE, {"row_count": 1})
    seen = []
    real = retention.stored_params

    def checked(event, params):
        seen.append((event, params["row_count"]))
        return real(event, params)

    monkeypatch.setattr(retention, "stored_params", checked)
    await _old_rows(db, 7)
    await purge(engine, _cfg(tmp_path, purge_batch_size=3), AuditCategory.READS, 365, now=NOW)
    assert seen == [(AuditEvent.AUDIT_PURGE, 6), (AuditEvent.AUDIT_PURGE, 7)]
