"""The audit purge on MariaDB (innodb_snapshot_isolation) while writers go on: what the SQLite tests cannot run.

Not part of the pytest suite. It needs a throwaway MariaDB 11.8, migrated to the head of the checked-out commit (the
development environment; the tool reaches the database directly, no API is started):

    docker run -d --name ww-audit-purge-check -p 127.0.0.1:33141:3306 -e MARIADB_DATABASE=radio_monitoring \
        -e MARIADB_USER=radio_user -e MARIADB_PASSWORD=check_password -e MARIADB_ROOT_PASSWORD=check_root \
        mariadb:11.8 --default-time-zone=+00:00
    # MYSETTINGS_APP__ENVIRONMENT=development, MYSETTINGS_DATABASE__HOST=127.0.0.1, __PORT=33141, __NAME, __USER,
    # __PASSWORD as above, then:
    venv/Scripts/python -m app.backend.cli.migrations_manager migrate
    venv/Scripts/python tests/docker/audit_purge.py <scratch directory for the archives>
    docker rm -f -v ww-audit-purge-check

AUDIT_PURGE_ROWS (60000) old rows of the category reads, AUDIT_PURGE_WRITERS (8) writers. Checks:
  A  the retention run (retention 365 days, 5000 rows a DELETE, 20000 rows an archive) while the writers insert audit
     rows, each in a transaction that reads the log first, as a request does: no error on either side (1020 shows as
     an OperationalError), no insert slower than 5 s, every old row gone, every young and every new row kept
  B  the archives hold exactly the removed ids, each once, and verify; one audit.purge row per archive, its range and
     count those of the manifest once the run is complete (the row is moved on by every batch: an UPDATE after the
     DELETE of its transaction, which must not answer 1020 either)
  C  a second purge while one runs is refused (GET_LOCK), from another engine as another process would be
  D  the restore carry-over (services/backups/carry_over.py) on two MariaDB schemas: a copy of the tables taken
     before the purge gets the purge applied again and the audit.purge rows inserted, params read from LONGTEXT; a
     second pass applies nothing. Needs the root password of the container (AUDIT_PURGE_ROOT_PASSWORD, check_root)
Exit 0 when nothing is wrong.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Set

import sqlalchemy as sa
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.backend.config import AuditConfig, settings
from app.backend.database import close_audit_settings_engine
from app.backend.enums.audit import AuditCategory, AuditEvent
from app.backend.models.audit import AuditLog
from app.backend.models.audit_settings import AuditSetting
from app.backend.services.audit.archive import list_archives, read_archive, verify_archive
from app.backend.services.audit.retention import PurgeRefused, purge, purge_lock, run_retention
from app.backend.services.audit.writer import create_audit_log
from app.backend.services.backups.carry_over import carry_over
from app.backend.utils.columns import table_of

ROWS = int(os.environ.get("AUDIT_PURGE_ROWS", "60000"))
WRITERS = int(os.environ.get("AUDIT_PURGE_WRITERS", "8"))
ROOT_PASSWORD = os.environ.get("AUDIT_PURGE_ROOT_PASSWORD", "check_root")
COPY_SCHEMA = "audit_purge_copy"
NOW = datetime.now(timezone.utc)
OLD = (NOW - timedelta(days=400)).replace(tzinfo=None)
YOUNG = (NOW - timedelta(days=100)).replace(tzinfo=None)
TABLE = table_of(AuditLog)

wrong: List[str] = []


def check(condition: bool, text: str) -> None:
    print(("  ok   " if condition else "  FAIL ") + text)
    if not condition:
        wrong.append(text)


def _row(index: int, created_at: datetime, event: AuditEvent = AuditEvent.SEARCH_TAGS) -> Dict[str, object]:
    resource_type, action = event.code.split(".", 1)
    return {"event": event.code, "category": event.category.value, "action": action, "resource_type": resource_type,
            "params": {"result_count": index % 50}, "success": True, "created_at": created_at,
            "ip_address": "10.0.0.9", "user_id": 1 + index % 20, "new_values": {"params": {"q": f"x{index}"}}}


async def fill(engine: AsyncEngine) -> Dict[str, Set[int]]:
    """ROWS old reads rows (old), 2000 young ones (young), 500 old rows of the category dictionaries (other); the
    ids of each"""
    async with engine.begin() as conn:
        await conn.execute(sa.delete(TABLE))
        await conn.execute(sa.delete(table_of(AuditSetting)))
        await conn.execute(sa.insert(table_of(AuditSetting)).values(
            category="reads", enabled=True, retention_days=365, updated_at=YOUNG))
    for start in range(0, ROWS, 5000):
        async with engine.begin() as conn:
            await conn.execute(sa.insert(TABLE), [_row(i, OLD - timedelta(seconds=i))
                                                  for i in range(start, min(ROWS, start + 5000))])
    async with engine.begin() as conn:
        await conn.execute(sa.insert(TABLE), [_row(i, YOUNG) for i in range(2000)])
        await conn.execute(sa.insert(TABLE), [
            {**_row(i, OLD, AuditEvent.TAG_CREATE), "params": {"tag_name": f"T{i}"}} for i in range(500)])
        rows = (await conn.execute(sa.select(TABLE.c.id, TABLE.c.category, TABLE.c.created_at))).all()
    cutoff = (NOW - timedelta(days=365)).replace(tzinfo=None)
    return {"old": {r.id for r in rows if r.category == "reads" and r.created_at < cutoff},
            "young": {r.id for r in rows if r.category == "reads" and r.created_at >= cutoff},
            "other": {r.id for r in rows if r.category != "reads"}}


async def writer(engine: AsyncEngine, stop: asyncio.Event, written: List[int], slowest: List[float],
                 errors: List[str]) -> None:
    """A request's transaction over and over: a read of the log (the snapshot), then the audit row, a commit"""
    index = 0
    while not stop.is_set():
        index += 1
        began = time.monotonic()
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                await session.exec(select(func.max(col(AuditLog.id))))
                row = await create_audit_log(session, AuditEvent.SEARCH_TAGS, params={"result_count": index})
                await session.commit()
                if row is not None:
                    written.append(row.id)
        except SQLAlchemyError as exc:      # what the check looks for: 1020 or a lock wait timeout of a writer
            errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
        slowest[0] = max(slowest[0], time.monotonic() - began)
        await asyncio.sleep(0.005)


async def check_purge(engine: AsyncEngine, cfg: AuditConfig, ids: Dict[str, Set[int]]) -> None:
    print(f"A  retention of {len(ids['old'])} rows while {WRITERS} writers insert")
    stop = asyncio.Event()
    written: List[int] = []
    slowest = [0.0]
    errors: List[str] = []
    writers = [asyncio.create_task(writer(engine, stop, written, slowest, errors)) for _ in range(WRITERS)]
    began = time.monotonic()
    purge_error = ""
    outcomes = []
    try:
        outcomes = await run_retention(engine, cfg, now=NOW)
    except SQLAlchemyError as exc:    # what the check looks for: 1020 would arrive here
        purge_error = f"{type(exc).__name__}: {str(exc)[:300]}"
    took = time.monotonic() - began
    stop.set()
    await asyncio.gather(*writers)
    check(not purge_error, f"the purge finished without an error in {took:.1f} s {purge_error}")
    check(not errors, f"no writer failed ({len(written)} rows written meanwhile) {errors[:3]}")
    check(slowest[0] < 5, f"the slowest write took {slowest[0]:.2f} s (limit 5 s)")
    removed = sum(outcome.count for outcome in outcomes)
    check(removed == len(ids["old"]), f"removed {removed} of {len(ids['old'])} old rows")
    async with engine.connect() as conn:
        left = set((await conn.execute(sa.select(TABLE.c.id))).scalars())
        purge_rows = (await conn.execute(sa.select(TABLE.c.id, TABLE.c.params, TABLE.c.category, TABLE.c.user_id)
                                         .where(TABLE.c.event == AuditEvent.AUDIT_PURGE.code)
                                         .order_by(TABLE.c.id))).all()
    check(not (left & ids["old"]), "no old row is left")
    check(ids["young"] | ids["other"] <= left, "every young row and every row of another category is kept")
    check(set(written) <= left, "every row written during the purge is kept")

    print("B  the archives")
    manifests = list_archives(cfg.archive_dir)
    archived: List[int] = []
    for manifest in manifests:
        folder = Path(cfg.archive_dir) / manifest.name
        check(verify_archive(folder), f"{manifest.name} verifies ({manifest.row_count} rows)")
        archived.extend(int(row["id"]) for row in read_archive(folder))
    check(len(archived) == len(set(archived)), "no row is in two archives")
    check(set(archived) == ids["old"], f"the archives hold exactly the removed ids ({len(archived)})")
    check(all(m.row_count <= cfg.purge_max_rows for m in manifests), f"{len(manifests)} archives, each within "
                                                                     f"{cfg.purge_max_rows} rows")
    check(len(purge_rows) == len(manifests), f"{len(purge_rows)} audit.purge rows for {len(manifests)} archives")
    by_name = {m.name: m for m in manifests}
    for row in purge_rows:
        params = row.params
        manifest = by_name.get(params["archive_name"])
        check(manifest is not None and row.category == "audit" and row.user_id is None
              and (params["row_count"], params["min_id"], params["max_id"], params["archive_sha256"], params["via"])
              == (manifest.row_count, manifest.min_id, manifest.max_id, manifest.sha256, "retention"),
              f"audit.purge row {row.id} names {params['archive_name']}")


async def check_lock(engine: AsyncEngine, cfg: AuditConfig) -> None:
    print("C  one purge at a time")
    other = create_async_engine(settings.database.url)       # another process: its own connections
    try:
        async with purge_lock(engine):
            try:
                await purge(other, cfg, AuditCategory.DICTIONARIES, 365, now=NOW)
                check(False, "a second purge ran while the lock was held")
            except PurgeRefused as exc:
                check(exc.code == "running", "a second purge is refused while one runs")
        result = await purge(other, cfg, AuditCategory.DICTIONARIES, 365, now=NOW)
        check(result.count == 500, f"after the release it runs ({result.count} rows of dictionaries)")
    finally:
        await other.dispose()


def _root_url(schema: str) -> str:
    db = settings.database
    return f"mysql+pymysql://root:{ROOT_PASSWORD}@{db.host}:{db.port}/{schema}?charset=utf8mb4"


def copy_schema() -> None:
    """Every table of the database copied into COPY_SCHEMA (the 'backup' taken before the purge)"""
    name = settings.database.name
    engine = sa.create_engine(_root_url(name))
    with engine.begin() as conn:
        conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{COPY_SCHEMA}`")
        conn.exec_driver_sql(f"CREATE DATABASE `{COPY_SCHEMA}` CHARACTER SET utf8mb4")
        conn.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        for table in sa.inspect(conn).get_table_names():
            conn.exec_driver_sql(f"CREATE TABLE `{COPY_SCHEMA}`.`{table}` LIKE `{name}`.`{table}`")
            conn.exec_driver_sql(f"INSERT INTO `{COPY_SCHEMA}`.`{table}` SELECT * FROM `{name}`.`{table}`")
    engine.dispose()


def check_carry_over(ids: Dict[str, Set[int]]) -> None:
    print("D  the restore carry-over on two schemas")
    name = settings.database.name
    engine = sa.create_engine(_root_url(name))
    try:
        with engine.begin() as conn:
            before = set(conn.exec_driver_sql(f"SELECT id FROM `{COPY_SCHEMA}`.audit_logs").scalars())
            purged = ids["old"] | ids["other"]       # check C purged the dictionaries rows as well
            check(purged <= before, f"the copy still holds the {len(purged)} purged rows")
            live_purges = conn.exec_driver_sql(
                f"SELECT COUNT(*) FROM `{name}`.audit_logs WHERE event = 'audit.purge'").scalar()
            first = carry_over(conn, name, COPY_SCHEMA, NOW)
            after = set(conn.exec_driver_sql(f"SELECT id FROM `{COPY_SCHEMA}`.audit_logs").scalars())
            copied = conn.exec_driver_sql(
                f"SELECT COUNT(*) FROM `{COPY_SCHEMA}`.audit_logs WHERE event = 'audit.purge'").scalar()
            second = carry_over(conn, name, COPY_SCHEMA, NOW)
            retention = conn.exec_driver_sql(
                f"SELECT retention_days FROM `{COPY_SCHEMA}`.audit_settings WHERE category = 'reads'").scalar()
        check(first.purges_reapplied == live_purges, f"{first.purges_reapplied} of {live_purges} purges applied again")
        check(not (after & purged), "the purged rows are gone from the copy")
        check(ids["young"] <= after, "rows no purge took stay in the copy")
        check(copied == live_purges, f"the copy holds the {copied} audit.purge rows")
        check(second.purges_reapplied == 0, "a second pass applies nothing")
        check(retention == 365, "the settings are those of the live data")
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{COPY_SCHEMA}`")
        engine.dispose()


async def main(archive_dir: str) -> int:
    engine = create_async_engine(settings.database.url, pool_size=WRITERS + 4)
    cfg = AuditConfig(archive_dir=archive_dir, purge_batch_size=5000, purge_max_rows=20000)
    try:
        async with engine.connect() as conn:
            version = (await conn.execute(sa.text("SELECT VERSION()"))).scalar()
            isolation = (await conn.execute(sa.text("SELECT @@innodb_snapshot_isolation"))).scalar()
        print(f"{version}, innodb_snapshot_isolation={isolation}")
        check(str(isolation) in ("1", "ON"), "the server runs with innodb_snapshot_isolation")
        ids = await fill(engine)
        await asyncio.to_thread(copy_schema)
        await check_purge(engine, cfg, ids)
        await check_lock(engine, cfg)
        await asyncio.to_thread(check_carry_over, ids)
    finally:
        await close_audit_settings_engine()      # the writers read the audit settings on it
        await engine.dispose()
    print("FAILED: " + "; ".join(wrong) if wrong else "all checks passed")
    return 1 if wrong else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: audit_purge.py <scratch directory for the archives>")
    sys.exit(asyncio.run(main(sys.argv[1])))
