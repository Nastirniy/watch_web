"""040_audit_settings: the switch and the retention of every audit category (table audit_settings).

A fresh install gets it from 040 (listed in TABLES_OWNED_BY_LATER_REVISIONS); the create is guarded, so a second run
leaves the table and its rows as they are. An expand migration: CONTRACT = False.
"""
import sqlite3
from pathlib import Path

from alembic.script import ScriptDirectory

from app.backend.migrations.support.policy import check_revision_source
from app.backend.models.audit_settings import AuditSetting
from app.backend.utils.columns import table_of
from tests.migration_helpers import HEAD, run_downgrade, run_migrate
from tests.paths import BACKEND_DIR, PROJECT_ROOT

REVISION = "040_audit_settings"
PREVIOUS = "039_user_home_group"
COLUMNS = {"category", "enabled", "retention_days", "updated_at", "updated_by"}


def tables(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    conn.close()
    return names


def test_040_is_the_head_and_an_expand_migration():
    scripts = ScriptDirectory(str(PROJECT_ROOT / "app" / "backend" / "migrations"))
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS
    assert scripts.get_revision(HEAD) is not None and scripts.get_revision(REVISION) is not None
    text = (BACKEND_DIR / "migrations" / "versions" / f"{REVISION}.py").read_text(encoding="utf-8")
    assert "\nCONTRACT = False\n" in text
    assert check_revision_source(text) == []
    owned = (BACKEND_DIR / "migrations" / "versions" / "002_sync_schema_with_models.py").read_text(encoding="utf-8")
    assert '"audit_settings",  # 040_audit_settings' in owned


def test_the_migration_makes_the_table_of_the_model():
    assert {column.name for column in table_of(AuditSetting).columns} == COLUMNS
    assert [column.name for column in table_of(AuditSetting).primary_key] == ["category"]


def test_fresh_install_down_and_up_again(tmp_path):
    db_file = tmp_path / "settings.db"
    first = run_migrate(db_file)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "audit_settings" in tables(db_file)
    conn = sqlite3.connect(db_file)
    info = {row[1]: row for row in conn.execute("pragma table_info(audit_settings)")}
    assert set(info) == COLUMNS
    assert info["category"][5] == 1, "category is the primary key"
    assert info["enabled"][3] == 1 and info["retention_days"][3] == 0, "enabled NOT NULL, retention_days nullable"
    # the migration creates the table empty: seeding gives every category its row (bootstrap/seed.py), and a
    # category without a row is on (tests/audit/test_audit_settings.py)
    assert conn.execute("select count(*) from audit_settings").fetchone() == (0,)
    conn.execute("insert into audit_settings (category, enabled, retention_days) values ('reads', 0, 400)")
    conn.commit()
    try:
        conn.execute("insert into audit_settings (category, enabled) values ('reads', 1)")
        raise AssertionError("one row per category")
    except sqlite3.IntegrityError:
        conn.rollback()
    conn.close()

    # a second run leaves the table and its rows as they are
    again = run_migrate(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select enabled, retention_days from audit_settings where category = 'reads'").fetchone() \
        == (0, 400)
    conn.close()

    down = run_downgrade(db_file, PREVIOUS)
    assert down.returncode == 0, down.stdout + down.stderr
    assert "audit_settings" not in tables(db_file)

    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select count(*) from audit_settings").fetchone() == (0,)
    conn.close()
