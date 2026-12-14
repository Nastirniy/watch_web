"""042_audit_workspace: audit_logs.workspace_key (null, VARCHAR(24)) with its index, guarded; not a contract migration"""
import sqlite3
from pathlib import Path

from alembic.script import ScriptDirectory

from app.backend.migrations.support.policy import check_revision_source
from tests.migration_helpers import HEAD, run_downgrade, run_migrate
from tests.paths import BACKEND_DIR, PROJECT_ROOT

REVISION = "042_audit_workspace"
PREVIOUS = "041_places"
INDEX = "ix_audit_logs_workspace_key"


def audit_columns(db_file: Path) -> dict:
    conn = sqlite3.connect(db_file)
    columns = {row[1]: row for row in conn.execute("pragma table_info(audit_logs)")}
    conn.close()
    return columns


def audit_indexes(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[1] for row in conn.execute("pragma index_list(audit_logs)")}
    conn.close()
    return names


def test_042_is_in_the_chain_and_not_a_contract_migration():
    scripts = ScriptDirectory(str(PROJECT_ROOT / "app" / "backend" / "migrations"))
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS
    assert scripts.get_revision(HEAD) is not None
    text = (BACKEND_DIR / "migrations" / "versions" / f"{REVISION}.py").read_text(encoding="utf-8")
    assert "\nCONTRACT = False\n" in text
    assert check_revision_source(text) == []


def test_up_down_and_up_again(tmp_path):
    db_file = tmp_path / "workspace.db"
    first = run_migrate(db_file)
    assert first.returncode == 0, first.stdout + first.stderr
    column = audit_columns(db_file)["workspace_key"]
    assert column[3] == 0, "nullable"
    assert "24" in column[2]
    assert INDEX in audit_indexes(db_file)

    conn = sqlite3.connect(db_file)
    conn.execute("insert into audit_logs (action, resource_type, success, created_at, workspace_key) "
                 "values ('create', 'tag', 1, '2026-12-14 10:00:00', 'g:5')")
    conn.commit()
    conn.close()

    down = run_downgrade(db_file, PREVIOUS)
    assert down.returncode == 0, down.stdout + down.stderr
    assert "workspace_key" not in audit_columns(db_file)
    assert INDEX not in audit_indexes(db_file)
    conn = sqlite3.connect(db_file)
    assert conn.execute("select action, resource_type from audit_logs where resource_type = 'tag'").fetchall() == [("create", "tag")]
    conn.close()

    again = run_migrate(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
    assert audit_columns(db_file)["workspace_key"][3] == 0
    assert INDEX in audit_indexes(db_file)
    conn = sqlite3.connect(db_file)
    assert conn.execute("select workspace_key from audit_logs where resource_type = 'tag'").fetchall() == [(None,)]
    conn.close()

    second = run_migrate(db_file)      # every step is guarded
    assert second.returncode == 0, second.stdout + second.stderr
    assert sorted(name for name in audit_indexes(db_file) if name == INDEX) == [INDEX]
