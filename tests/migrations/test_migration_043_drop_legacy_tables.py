"""043_drop_legacy_tables: the *_v1 tables, the logs of 022 / 023 / 029 and export_jobs are dropped after a full copy
of their rows into migration.table_drop audit rows; a contract migration that keeps min_code_head at 039; the
downgrade creates the tables again, empty."""
import json
import sqlite3
from pathlib import Path

from alembic.script import ScriptDirectory

from app.backend.migrations.support.policy import check_revision_source
from tests.migration_helpers import (
    BEFORE_LEGACY_DROP,
    HEAD,
    make_pre_authz_database,
    run_downgrade,
    run_migrate,
    run_upgrade,
)
from tests.paths import BACKEND_DIR, PROJECT_ROOT

REVISION = "043_drop_legacy_tables"
DROPPED = ("user_roles_v1", "user_post_access_v1", "authz_v2_migration_log", "authz_v3_migration_log",
           "builtin_roles_migration_log", "export_jobs")
LOGS = ("authz_v2_migration_log", "authz_v3_migration_log", "builtin_roles_migration_log")
STAMP = "2026-01-01 00:00:00"
NAME = "\u0406\u043c'\u044f"     # non-ASCII text survives the copy


def tables(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    conn.close()
    return names


def drop_rows(db_file: Path) -> dict:
    """table name -> [(params, old_values)] of the migration.table_drop rows, in id order (a row written before a
    downgrade below 031 lost its params with the column: left out)"""
    conn = sqlite3.connect(db_file)
    found: dict = {}
    for category, resource_type, action, params, old_values in conn.execute(
            "select category, resource_type, action, params, old_values from audit_logs"
            " where event = 'migration.table_drop' and params is not null order by id"):
        assert (category, resource_type, action) == ("system", "migration", "table_drop")
        params = json.loads(params)
        found.setdefault(params["table_name"], []).append((params, json.loads(old_values)))
    conn.close()
    return found


def min_code_head(db_file: Path):
    conn = sqlite3.connect(db_file)
    row = conn.execute("select min_code_head from schema_compat where id = 1").fetchone()
    conn.close()
    return row[0] if row else None


def legacy_database(tmp_path: Path) -> Path:
    """A database at 042 holding every table 043 drops, with rows (a fresh install has the logs and
    user_post_access_v1; user_roles_v1 and export_jobs are created here as upgraded production databases have them)"""
    db_file = tmp_path / "legacy.db"
    up = run_upgrade(db_file, BEFORE_LEGACY_DROP)
    assert up.returncode == 0, up.stdout + up.stderr
    conn = sqlite3.connect(db_file)
    conn.execute("create table user_roles_v1 (id integer primary key, user_id integer not null,"
                 " role_id integer not null, assigned_at datetime not null)")
    conn.execute("create table export_jobs (id integer primary key, user_id integer not null, job_type varchar(20)"
                 " not null, post_ids json, status varchar(15) not null, created_at datetime not null)")
    conn.executemany("insert into user_roles_v1 values (?, ?, ?, ?)", [(1, 3, 2, STAMP), (2, 4, 5, STAMP)])
    conn.execute("insert into user_post_access_v1 values (7, 3, 8, 1, ?)", (STAMP,))
    conn.execute("insert into export_jobs values (1, 3, 'csv_export', '[7, 8]', 'pending', ?)", (STAMP,))
    for log in LOGS:
        conn.execute(f"delete from {log}")     # 023 and 030 wrote their converted marker on the fresh install
        conn.execute(f"insert into {log} (id, kind, ref_id, data) values (1, 'converted', null, ?)",
                     (json.dumps({"users": 5, "name": NAME}),))
    conn.commit()
    conn.close()
    return db_file


def test_043_is_in_the_chain_and_a_contract_migration():
    scripts = ScriptDirectory(str(PROJECT_ROOT / "app" / "backend" / "migrations"))
    assert scripts.get_revision(REVISION).down_revision == BEFORE_LEGACY_DROP
    assert scripts.get_revision(HEAD) is not None
    text = (BACKEND_DIR / "migrations" / "versions" / f"{REVISION}.py").read_text(encoding="utf-8")
    assert "\nCONTRACT = True\n" in text
    assert 'set_min_code_head(op, "039_user_home_group")' in text
    assert check_revision_source(text) == []


def test_the_rows_are_copied_into_audit_rows_then_the_tables_dropped(tmp_path):
    db_file = legacy_database(tmp_path)
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    assert not set(DROPPED) & tables(db_file)
    assert min_code_head(db_file) == "039_user_home_group"

    copies = drop_rows(db_file)
    assert set(copies) == set(DROPPED), "one row per table"
    for name, rows in copies.items():
        ((params, old_values),) = rows
        assert params == {"table_name": name, "revision": REVISION, "row_count": len(old_values["rows"]), "part": 1,
                          "part_count": 1}
    (_, roles), = copies["user_roles_v1"]
    assert roles == {"columns": ["id", "user_id", "role_id", "assigned_at"],
                     "rows": [{"id": 1, "user_id": 3, "role_id": 2, "assigned_at": "2026-01-01T00:00:00"},
                              {"id": 2, "user_id": 4, "role_id": 5, "assigned_at": "2026-01-01T00:00:00"}]}
    (_, access), = copies["user_post_access_v1"]
    assert access["rows"] == [{"id": 7, "user_id": 3, "post_id": 8, "can_write": True,
                               "created_at": "2026-01-01T00:00:00"}]
    (_, jobs), = copies["export_jobs"]
    assert jobs["rows"][0]["post_ids"] == [7, 8], "a JSON column is copied as JSON"
    for log in LOGS:
        (_, logged), = copies[log]
        assert logged["rows"] == [{"id": 1, "kind": "converted", "ref_id": None,
                                   "data": {"users": 5, "name": NAME}}], log

    again = run_migrate(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
    assert drop_rows(db_file) == copies, "nothing to drop at head: no new row"


def test_a_large_table_is_copied_in_parts(tmp_path):
    db_file = tmp_path / "large.db"
    assert run_upgrade(db_file, BEFORE_LEGACY_DROP).returncode == 0
    conn = sqlite3.connect(db_file)
    conn.execute("delete from authz_v2_migration_log")
    conn.executemany("insert into authz_v2_migration_log (kind, ref_id, data) values ('removed_grant', ?, ?)",
                     [(index, json.dumps({"text": "x" * 1000})) for index in range(1500)])
    conn.commit()
    conn.close()
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr

    parts = drop_rows(db_file)["authz_v2_migration_log"]
    assert len(parts) == 2
    assert [params["part"] for params, _ in parts] == [1, 2]
    assert {(params["part_count"], params["row_count"]) for params, _ in parts} == {(2, 1500)}
    rows = [row for _, old_values in parts for row in old_values["rows"]]
    assert [row["ref_id"] for row in rows] == list(range(1500))
    assert all(len(json.dumps(old_values)) < 1_100_000 for _, old_values in parts)


def test_a_part_of_cyrillic_rows_stays_under_the_limit_as_stored(tmp_path):
    """SQLAlchemy writes non-ASCII as \\uXXXX (6 characters each): the part size is measured so"""
    db_file = tmp_path / "cyrillic.db"
    assert run_upgrade(db_file, BEFORE_LEGACY_DROP).returncode == 0
    conn = sqlite3.connect(db_file)
    conn.execute("delete from authz_v2_migration_log")
    conn.executemany("insert into authz_v2_migration_log (kind, ref_id, data) values ('removed_grant', ?, ?)",
                     [(index, json.dumps({"text": "\u044f" * 500}, ensure_ascii=False)) for index in range(1500)])
    conn.commit()
    conn.close()
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr

    conn = sqlite3.connect(db_file)
    sizes = [len(row[0]) for row in conn.execute(
        "select old_values from audit_logs where event = 'migration.table_drop' and params like '%authz_v2%'")]
    conn.close()
    assert len(sizes) > 1, "about 4.5 MB as stored: several parts"
    assert max(sizes) < 1_100_000
    assert sum(len(old["rows"]) for _, old in drop_rows(db_file)["authz_v2_migration_log"]) == 1500


def test_a_converted_legacy_database_keeps_its_legacy_rows_in_the_audit_log(tmp_path):
    """The production path: 023 renamed user_roles / user_post_access to *_v1, 043 copies and drops them"""
    db_file = make_pre_authz_database(tmp_path)
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    copies = drop_rows(db_file)
    assert copies["user_roles_v1"][0][0]["row_count"] == 4
    assert copies["user_post_access_v1"][0][0]["row_count"] == 2
    assert any(row["kind"] == "converted" for row in copies["authz_v2_migration_log"][0][1]["rows"])
    assert not set(DROPPED) & tables(db_file)


def test_a_fresh_install_and_the_downgrade(tmp_path):
    db_file = tmp_path / "fresh.db"
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    assert not set(DROPPED) & tables(db_file)
    # a fresh install has the logs and user_post_access_v1 (003 creates user_post_access, 023 renames it), all empty
    copies = drop_rows(db_file)
    assert set(copies) == {*LOGS, "user_post_access_v1"}
    assert copies["user_post_access_v1"][0][0]["row_count"] == 0

    down = run_downgrade(db_file, BEFORE_LEGACY_DROP)
    assert down.returncode == 0, down.stdout + down.stderr
    assert set(DROPPED) <= tables(db_file)
    conn = sqlite3.connect(db_file)
    for name in DROPPED:
        assert conn.execute(f"select count(*) from {name}").fetchone()[0] == 0, name
    conn.close()
    assert min_code_head(db_file) == "039_user_home_group"

    again = run_migrate(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
    assert not set(DROPPED) & tables(db_file)
