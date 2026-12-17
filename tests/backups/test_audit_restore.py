"""A restore keeps the purges and the settings of the audit log (part 6, task 10): rows a purge removed after the
backup was taken are removed again, the purge rows come along, the switches and retentions stay as they are now.

The fixture conn (tests/backups/conftest.py): the main database is the live data, "incoming" the restored backup.
"""
import json
from datetime import datetime, timezone

import sqlalchemy as sa

from app.backend.models import metadata
from app.backend.services.backups.carry_over import carry_over
from app.backend.services.backups.restore import _merge

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
OLD = datetime(2025, 1, 5, 9, 0, 0, tzinfo=timezone.utc)
CUTOFF = "2025-12-10T04:15:00+00:00"
AFTER_CUTOFF = datetime(2026, 3, 1, 9, 0, 0, tzinfo=timezone.utc)
PURGED_AT = datetime(2026, 12, 10, 4, 15, 0, tzinfo=timezone.utc)


def t(name: str, schema=None) -> sa.Table:
    return metadata.tables[name].to_metadata(sa.MetaData(), schema=schema)


def add_row(conn, row_id, schema=None, event="search.tags", category="reads", created_at=OLD, **values):
    resource_type, action = event.split(".", 1)
    conn.execute(sa.insert(t("audit_logs", schema)).values(
        id=row_id, event=event, category=category, action=action, resource_type=resource_type, success=True,
        created_at=created_at, **values))


def purge_params(sha256="ab" * 32, category="reads", max_id=3, min_id=1, count=3) -> dict:
    return {"category_name": category, "older_than_days": 365, "cutoff": CUTOFF, "row_count": count, "min_id": min_id,
            "max_id": max_id, "archive_name": f"20261210T041500Z-{category}", "archive_sha256": sha256, "via": "cli"}


def add_purge(conn, row_id, schema=None, created_at=PURGED_AT, **params):
    add_row(conn, row_id, schema, event="audit.purge", category="audit", created_at=created_at,
            params=purge_params(**params))


def ids(conn, schema="incoming") -> list:
    table = t("audit_logs", schema)
    return list(conn.execute(sa.select(table.c.id).order_by(table.c.id)).scalars())


def test_a_purge_made_after_the_backup_is_applied_again(conn):
    # live: rows 1-3 were purged (purge row 9); the backup still has them
    add_row(conn, 4, created_at=AFTER_CUTOFF)
    add_purge(conn, 9)
    for row_id in (1, 2, 3):
        add_row(conn, row_id, "incoming")
    add_row(conn, 4, "incoming", created_at=AFTER_CUTOFF)                   # younger than the cutoff: stays
    add_row(conn, 5, "incoming", event="tag.create", category="dictionaries")   # another category: stays
    add_row(conn, 6, "incoming")                                             # above max_id: no purge took it

    result = carry_over(conn, None, "incoming", NOW)

    assert result.purges_reapplied == 1
    assert ids(conn) == [4, 5, 6, 9]
    table = t("audit_logs", "incoming")
    row = conn.execute(sa.select(table).where(table.c.id == 9)).mappings().one()
    assert (row["event"], row["category"], row["created_at"]) == ("audit.purge", "audit", PURGED_AT)
    assert row["params"] == purge_params()
    # the live data is not touched
    assert ids(conn, None) == [4, 9]


def test_a_purge_the_backup_already_has_is_not_applied_twice(conn):
    """Matched by the sha256 of the archive: the backup was taken after that purge"""
    add_purge(conn, 9)
    add_purge(conn, 9, "incoming")
    add_row(conn, 2, "incoming")        # would match the purge's range, but the purge is already part of the backup
    result = carry_over(conn, None, "incoming", NOW)
    assert result.purges_reapplied == 0
    assert ids(conn) == [2, 9]


def test_a_purge_the_backup_caught_half_way_is_taken_on(conn):
    """The purge row is moved on batch by batch: a backup taken between two batches holds the row with the last id
    of the first batch. The rows of the later batches are removed again and the row says so."""
    for schema in (None, "incoming"):
        add_row(conn, 9, schema, created_at=AFTER_CUTOFF)         # younger than the cutoff: stays
    # the backup: batch 1 (ids 1 to 3) was gone when it was taken, batch 2 (4 to 6) still there, its row says 3
    for row_id in (4, 5, 6):
        add_row(conn, row_id, "incoming")
    add_purge(conn, 50, "incoming", max_id=3, count=3)
    # the live data: the purge finished (ids 1 to 6)
    add_purge(conn, 50, None, max_id=6, count=6)
    result = carry_over(conn, None, "incoming", NOW)
    assert result.purges_reapplied == 1
    assert ids(conn) == [9, 50]
    table = t("audit_logs", "incoming")
    stored = conn.execute(sa.select(table.c.params).where(table.c.id == 50)).scalar()
    assert (stored["max_id"], stored["row_count"]) == (6, 6)
    # the other way round (the live purge row is behind the backup's): nothing is undone, nothing removed
    assert carry_over(conn, None, "incoming", NOW).purges_reapplied == 0


def test_a_backup_ahead_of_the_live_purge_row_is_left_alone(conn):
    for row_id in (4, 5):
        add_row(conn, row_id, "incoming")
    add_purge(conn, 50, "incoming", max_id=6, count=6)
    add_purge(conn, 50, None, max_id=3, count=3)
    assert carry_over(conn, None, "incoming", NOW).purges_reapplied == 0
    assert ids(conn) == [4, 5, 50]


def test_only_the_purges_after_the_backup_are_applied(conn):
    add_purge(conn, 9, sha256="aa" * 32, max_id=1, min_id=1, count=1)
    add_purge(conn, 12, sha256="bb" * 32, category="dictionaries", max_id=11, min_id=10, count=2)
    add_purge(conn, 9, "incoming", sha256="aa" * 32, max_id=1, min_id=1, count=1)
    add_row(conn, 10, "incoming", event="tag.create", category="dictionaries")
    add_row(conn, 11, "incoming", event="tag.create", category="dictionaries")
    add_row(conn, 8, "incoming")                 # reads, old: only the dictionaries purge is new
    result = carry_over(conn, None, "incoming", NOW)
    assert result.purges_reapplied == 1
    assert ids(conn) == [8, 9, 12]


def test_a_purge_row_whose_id_is_taken_gets_a_new_one(conn):
    """The backup is of another history above that id (a restore before): the row is kept under a free id"""
    add_purge(conn, 9)
    add_row(conn, 9, "incoming", event="tag.create", category="dictionaries", created_at=AFTER_CUTOFF)
    add_row(conn, 1, "incoming")
    result = carry_over(conn, None, "incoming", NOW)
    assert result.purges_reapplied == 1
    table = t("audit_logs", "incoming")
    rows = conn.execute(sa.select(table.c.id, table.c.event).order_by(table.c.id)).all()
    assert [row.event for row in rows] == ["tag.create", "audit.purge"] and rows[1].id > 9


def test_purge_rows_are_never_removed_by_a_reapplied_purge(conn):
    """A purge of the category audit leaves the records of purges, in the backup too"""
    add_purge(conn, 20, sha256="cc" * 32, category="audit", max_id=15, min_id=1, count=2)
    add_purge(conn, 5, "incoming", sha256="dd" * 32, created_at=OLD)       # an old purge the backup knows
    add_row(conn, 6, "incoming", event="audit.settings_update", category="audit")
    result = carry_over(conn, None, "incoming", NOW)
    assert result.purges_reapplied == 1
    assert ids(conn) == [5, 20]


def test_idempotent_and_the_two_passes_of_a_restore_add_up(conn):
    add_purge(conn, 9)
    add_row(conn, 1, "incoming")
    first = carry_over(conn, None, "incoming", NOW)
    second = carry_over(conn, None, "incoming", NOW)
    assert (first.purges_reapplied, second.purges_reapplied) == (1, 0)
    assert ids(conn) == [9]
    assert _merge(first, second).purges_reapplied == 1


def test_params_stored_as_text_are_read(conn):
    """MariaDB reflects a JSON column as LONGTEXT: the params of a purge row arrive as a string there"""
    conn.exec_driver_sql("DROP TABLE audit_logs")
    conn.exec_driver_sql(
        "CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, event VARCHAR(64), category VARCHAR(24), "
        "action VARCHAR(100) NOT NULL, resource_type VARCHAR(50) NOT NULL, params TEXT, success BOOLEAN, "
        "created_at DATETIME)")
    conn.execute(sa.text(
        "INSERT INTO audit_logs (id, event, category, action, resource_type, params, success, created_at) "
        "VALUES (9, 'audit.purge', 'audit', 'purge', 'audit', :params, 1, '2026-12-10 04:15:00')"),
        {"params": json.dumps(purge_params())})
    add_row(conn, 1, "incoming")
    add_row(conn, 4, "incoming", created_at=AFTER_CUTOFF)
    result = carry_over(conn, None, "incoming", NOW)
    assert result.purges_reapplied == 1
    assert ids(conn) == [4, 9]
    table = t("audit_logs", "incoming")
    assert conn.execute(sa.select(table.c.params).where(table.c.id == 9)).scalar() == purge_params()


def test_a_backup_from_before_the_catalog_restores_cleanly(conn):
    """No event / category / params columns (before migration 031): nothing is applied, nothing fails"""
    conn.exec_driver_sql("DROP TABLE incoming.audit_logs")
    conn.exec_driver_sql(
        "CREATE TABLE incoming.audit_logs (id INTEGER PRIMARY KEY, action VARCHAR(100) NOT NULL, "
        "resource_type VARCHAR(50) NOT NULL, success BOOLEAN, created_at DATETIME)")
    conn.exec_driver_sql(
        "INSERT INTO incoming.audit_logs (id, action, resource_type, success, created_at) "
        "VALUES (1, 'search', 'tags', 1, '2025-01-05 09:00:00')")
    add_purge(conn, 9)
    result = carry_over(conn, None, "incoming", NOW)
    assert result.purges_reapplied == 0
    assert conn.exec_driver_sql("SELECT id FROM incoming.audit_logs").all() == [(1,)]


def test_a_backup_or_live_data_without_the_audit_table(conn):
    add_purge(conn, 9)
    conn.exec_driver_sql("DROP TABLE incoming.audit_logs")
    assert carry_over(conn, None, "incoming", NOW).purges_reapplied == 0
    conn.exec_driver_sql("DROP TABLE audit_logs")
    assert carry_over(conn, None, "incoming", NOW).purges_reapplied == 0


# ---------------------------------------------------------------- settings

def settings_rows(conn, schema="incoming") -> list:
    table = t("audit_settings", schema)
    return [tuple(row) for row in conn.execute(
        sa.select(table.c.category, table.c.enabled, table.c.retention_days, table.c.updated_by)
        .order_by(table.c.category))]


def add_setting(conn, category, schema=None, enabled=True, retention_days=None, updated_by=None):
    conn.execute(sa.insert(t("audit_settings", schema)).values(
        category=category, enabled=enabled, retention_days=retention_days, updated_at=OLD, updated_by=updated_by))


def test_settings_changed_after_the_backup_survive(conn):
    """A category switched off, or given a retention, after the backup stays so: a restore never switches the log
    back on or brings back rows the retention is about to remove"""
    add_setting(conn, "reads", enabled=False, retention_days=365, updated_by=7)
    add_setting(conn, "data", retention_days=400)
    add_setting(conn, "reads", "incoming")
    add_setting(conn, "data", "incoming", enabled=False)
    add_setting(conn, "exports", "incoming", retention_days=200)      # no such row now: on, kept
    carry_over(conn, None, "incoming", NOW)
    assert settings_rows(conn) == [("data", True, 400, None), ("reads", False, 365, 7)]
    carry_over(conn, None, "incoming", NOW)
    assert settings_rows(conn) == [("data", True, 400, None), ("reads", False, 365, 7)]
    assert settings_rows(conn, None) == [("data", True, 400, None), ("reads", False, 365, 7)]


def test_settings_of_a_backup_from_before_the_table(conn):
    """Before migration 040: nothing to carry into; the migration creates the table and seeding the defaults"""
    add_setting(conn, "reads", enabled=False)
    conn.exec_driver_sql("DROP TABLE incoming.audit_settings")
    carry_over(conn, None, "incoming", NOW)
    assert not sa.inspect(conn).has_table("audit_settings", schema="incoming")


def test_live_data_from_before_the_table_leaves_the_backups_settings(conn):
    """undo-restore into a newer kept schema from older live data: its settings stay"""
    conn.exec_driver_sql("DROP TABLE audit_settings")
    add_setting(conn, "reads", "incoming", enabled=False)
    carry_over(conn, None, "incoming", NOW)
    assert settings_rows(conn) == [("reads", False, None, None)]
