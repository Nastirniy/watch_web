"""044_scope_tree_changes: the version of the scope tree (one row per transaction that changes it, auth/tree/cache.py).

A fresh install gets it from 044 (listed in TABLES_OWNED_BY_LATER_REVISIONS); the create is guarded, so a second run
leaves the table and its rows as they are. An expand migration: CONTRACT = False.
"""
import sqlite3
from pathlib import Path

from alembic.script import ScriptDirectory

from app.backend.migrations.support.policy import check_revision_source
from tests.migration_helpers import HEAD, run_downgrade, run_migrate
from tests.paths import BACKEND_DIR, PROJECT_ROOT

REVISION = "044_scope_tree_changes"
PREVIOUS = "043_drop_legacy_tables"


def tables(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    conn.close()
    return names


def test_044_is_the_head_and_an_expand_migration():
    scripts = ScriptDirectory(str(PROJECT_ROOT / "app" / "backend" / "migrations"))
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS
    assert HEAD == REVISION
    text = (BACKEND_DIR / "migrations" / "versions" / f"{REVISION}.py").read_text(encoding="utf-8")
    assert "\nCONTRACT = False\n" in text
    assert check_revision_source(text) == []


def test_fresh_install_down_and_up_again(tmp_path):
    db_file = tmp_path / "tree.db"
    first = run_migrate(db_file)
    assert first.returncode == 0, first.stdout + first.stderr
    conn = sqlite3.connect(db_file)
    assert {row[1] for row in conn.execute("pragma table_info(scope_tree_changes)")} == {"id", "removed", "created_at"}
    assert [row[1] for row in conn.execute("pragma index_list(scope_tree_changes)")] == []
    before = conn.execute("select count(*) from scope_tree_changes").fetchone()[0]
    conn.execute("insert into scope_tree_changes default values")
    conn.commit()
    assert conn.execute("select count(*) from scope_tree_changes").fetchone()[0] == before + 1
    assert conn.execute("select count(*) from scope_tree_changes where created_at is null or removed != 0"
                        ).fetchone() == (0,)
    conn.close()

    down = run_downgrade(db_file, PREVIOUS)
    assert down.returncode == 0, down.stdout + down.stderr
    assert "scope_tree_changes" not in tables(db_file)

    # a table that exists already keeps its rows
    conn = sqlite3.connect(db_file)
    conn.execute("create table scope_tree_changes (id integer primary key, removed integer not null default 0, "
                 "created_at datetime not null)")
    conn.execute("insert into scope_tree_changes (created_at) values ('2026-12-16 00:00:00')")
    conn.commit()
    conn.close()
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select count(*) from scope_tree_changes").fetchone() == (1,)
    conn.close()
