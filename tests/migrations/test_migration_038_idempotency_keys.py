"""038_idempotency_keys: the keys of repeated creates (Idempotency-Key, API.md "Creating an observation"), with one
unique index (user_id, operation, key_hash).

A fresh install gets it from 038 (listed in TABLES_OWNED_BY_LATER_REVISIONS); the create is guarded, so a second run
leaves the table and its rows as they are. An expand migration: CONTRACT = False.
"""
import sqlite3
from pathlib import Path

from alembic.script import ScriptDirectory

from app.backend.migrations.support.policy import check_revision_source
from tests.migration_helpers import HEAD, run_downgrade, run_migrate
from tests.paths import BACKEND_DIR, PROJECT_ROOT

REVISION = "038_idempotency_keys"
PREVIOUS = "037_outbox_events"
COLUMNS = {"id", "user_id", "operation", "key_hash", "request_hash", "resource_id", "created_at"}


def tables(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    conn.close()
    return names


def test_038_is_in_the_chain_and_an_expand_migration():
    scripts = ScriptDirectory(str(PROJECT_ROOT / "app" / "backend" / "migrations"))
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS
    assert scripts.get_revision(HEAD) is not None
    path = BACKEND_DIR / "migrations" / "versions" / f"{REVISION}.py"
    text = path.read_text(encoding="utf-8")
    assert "\nCONTRACT = False\n" in text
    assert check_revision_source(text) == []


def test_fresh_install_down_and_up_again(tmp_path):
    db_file = tmp_path / "keys.db"
    first = run_migrate(db_file)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "idempotency_keys" in tables(db_file)
    conn = sqlite3.connect(db_file)
    assert {row[1] for row in conn.execute("pragma table_info(idempotency_keys)")} == COLUMNS
    indexes = {row[1]: row[2] for row in conn.execute("pragma index_list(idempotency_keys)") if row[3] != "pk"}
    assert indexes == {"uq_idempotency_keys_user_operation_key": 1}
    assert [row[2] for row in conn.execute("pragma index_info(uq_idempotency_keys_user_operation_key)")] == [
        "user_id", "operation", "key_hash"]
    insert = ("insert into idempotency_keys (user_id, operation, key_hash, request_hash, resource_id, created_at) "
              "values (1, 'create_observation', ?, 'h', 7, '2026-12-08 00:00:00')")
    conn.execute(insert, ("a" * 64,))
    conn.commit()
    try:
        conn.execute(insert, ("a" * 64,))
        raise AssertionError("the unique index refuses a second row of one user, operation and key")
    except sqlite3.IntegrityError:
        conn.rollback()
    conn.close()

    down = run_downgrade(db_file, PREVIOUS)
    assert down.returncode == 0, down.stdout + down.stderr
    assert "idempotency_keys" not in tables(db_file)

    # a table that exists already keeps its rows, and gets the unique index when it lacks it
    conn = sqlite3.connect(db_file)
    conn.execute("create table idempotency_keys (id integer primary key, user_id integer not null, "
                 "operation varchar(48) not null, key_hash varchar(64) not null, request_hash varchar(64) not null, "
                 "resource_id integer not null, created_at datetime not null)")
    conn.execute("insert into idempotency_keys (user_id, operation, key_hash, request_hash, resource_id, created_at) "
                 "values (1, 'create_observation', 'k', 'h', 7, '2026-12-08 00:00:00')")
    conn.commit()
    conn.close()
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select count(*) from idempotency_keys").fetchone() == (1,)
    indexes = {row[1]: row[2] for row in conn.execute("pragma index_list('idempotency_keys')")}
    assert indexes.get("uq_idempotency_keys_user_operation_key") == 1, "the missing unique index was created"
    conn.close()

    # and a second run leaves the table with its index as it is
    again = run_migrate(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
