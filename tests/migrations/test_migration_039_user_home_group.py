"""039_user_home_group: users.home_group_id (a scope group as the home node of a user), with its foreign key and
index, guarded; a contract migration (the event scope key cg:<id> older code cannot read): min_code_head is 039."""
import sqlite3
from pathlib import Path

from alembic.script import ScriptDirectory

from app.backend.migrations.support.policy import check_revision_source
from tests.migration_helpers import HEAD, run_downgrade, run_migrate
from tests.paths import BACKEND_DIR, PROJECT_ROOT

REVISION = "039_user_home_group"
PREVIOUS = "038_idempotency_keys"
INDEX = "ix_users_home_group_id"


def user_columns(db_file: Path) -> dict:
    conn = sqlite3.connect(db_file)
    columns = {row[1]: row for row in conn.execute("pragma table_info(users)")}
    conn.close()
    return columns


def user_indexes(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[1] for row in conn.execute("pragma index_list(users)")}
    conn.close()
    return names


def foreign_keys(db_file: Path) -> set:
    """(column, referenced table) of the foreign keys of users"""
    conn = sqlite3.connect(db_file)
    keys = {(row[3], row[2]) for row in conn.execute("pragma foreign_key_list(users)")}
    conn.close()
    return keys


def min_code_head(db_file: Path):
    conn = sqlite3.connect(db_file)
    tables = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    row = conn.execute("select min_code_head from schema_compat where id = 1").fetchone() \
        if "schema_compat" in tables else None
    conn.close()
    return row[0] if row else None


def test_039_is_in_the_chain_and_a_contract_migration():
    scripts = ScriptDirectory(str(PROJECT_ROOT / "app" / "backend" / "migrations"))
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS
    assert scripts.get_revision(HEAD) is not None
    text = (BACKEND_DIR / "migrations" / "versions" / f"{REVISION}.py").read_text(encoding="utf-8")
    assert "\nCONTRACT = True\n" in text
    assert f'set_min_code_head(op, "{REVISION}")' in text
    assert check_revision_source(text) == []


def test_up_down_and_up_again(tmp_path):
    db_file = tmp_path / "home.db"
    first = run_migrate(db_file)
    assert first.returncode == 0, first.stdout + first.stderr
    column = user_columns(db_file)["home_group_id"]
    assert column[3] == 0, "nullable"
    assert INDEX in user_indexes(db_file)
    assert ("home_group_id", "scope_groups") in foreign_keys(db_file)
    assert ("post_id", "posts") in foreign_keys(db_file)
    assert min_code_head(db_file) == REVISION

    conn = sqlite3.connect(db_file)
    conn.execute("insert into scope_groups (id, name, parent_key, kind, is_deleted, created_at, updated_at) "
                 "values (5, 'Corps', 0, 'corps', 0, '2026-12-09 10:00:00', '2026-12-09 10:00:00')")
    conn.execute("insert into users (id, username, username_alias, is_active, is_deleted, created_at, updated_at, "
                 "user_type, home_group_id) values (70, 'staff', 'Staff', 1, 0, '2026-12-09 10:00:00', "
                 "'2026-12-09 10:00:00', 'viewer', 5)")
    conn.execute("insert into outbox_events (type, v, scope_key, permission, user_id, payload, occurred_at) values "
                 "('user.changed', 1, 'cg:5', 'user.view', 70, '{\"subject_user_id\":70}', '2026-12-09 10:00:00'), "
                 "('scope.changed', 1, 'g:5', 'post.view', null, '{}', '2026-12-09 10:00:00')")
    conn.commit()
    conn.close()

    down = run_downgrade(db_file, PREVIOUS)
    assert down.returncode == 0, down.stdout + down.stderr
    assert "home_group_id" not in user_columns(db_file)
    assert INDEX not in user_indexes(db_file)
    assert ("post_id", "posts") in foreign_keys(db_file), "the other foreign keys of users stay"
    assert min_code_head(db_file) is None, "no contract before 039"
    conn = sqlite3.connect(db_file)
    assert conn.execute("select username from users where id = 70").fetchone() == ("staff",)
    # older code cannot read the covering scope key: its events go with the column
    assert [row[0] for row in conn.execute("select scope_key from outbox_events order by id")] == ["g:5"]
    conn.close()

    again = run_migrate(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
    assert user_columns(db_file)["home_group_id"][3] == 0
    assert INDEX in user_indexes(db_file)
    assert ("home_group_id", "scope_groups") in foreign_keys(db_file)
    assert min_code_head(db_file) == REVISION
    conn = sqlite3.connect(db_file)
    assert conn.execute("select home_group_id from users where id = 70").fetchone() == (None,)
    conn.close()

    # a second run changes nothing (every step is guarded)
    second = run_migrate(db_file)
    assert second.returncode == 0, second.stdout + second.stderr
    assert sorted(name for name in user_indexes(db_file) if name == INDEX) == [INDEX]
