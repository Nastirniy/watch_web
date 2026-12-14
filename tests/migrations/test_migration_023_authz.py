"""023_authorization_v2: legacy roles, home posts and access rows become role assignments and user types; the log
and the *_v1 tables give an exact downgrade; a fresh install never has user_roles.

The legacy data is written into a database downgraded to 022_builtin_roles, the shape production has before the
upgrade (downgrading a fresh install recreates user_roles, controller ruling R5)."""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from app.backend.migrations.support.authz_v2 import _DISPLAY_SUFFIX, _VIEW_PART
from tests.migration_helpers import (
    BEFORE_LEGACY_DROP,
    LEGACY_USERS,
    PRE_AUTHZ_REVISION,
    PRE_AUTHZ_STAMP,
    make_pre_authz_database,
    run_downgrade,
    run_migrate_before_drop,
    snapshot_tables,
)
from tests.paths import PROJECT_ROOT

V3_SCHEMA = "029_authz_v3_schema"     # before 030_authorization_v3


def tables(conn) -> set:
    return {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}


def assignments(conn) -> set:
    return set(conn.execute(
        "select a.user_id, r.name, a.scope_key, a.scope_group_id, a.scope_post_id, a.created_by"
        " from role_assignments a join roles r on r.id = a.role_id").fetchall())


@pytest.mark.slow
def test_conversion_writes_assignments_types_and_log(tmp_path):
    db_file = make_pre_authz_database(tmp_path)
    result = run_migrate_before_drop(db_file)
    assert result.returncode == 0, result.stdout + result.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select version_num from alembic_version").fetchone()[0] == BEFORE_LEGACY_DROP
    conn.close()
    # The v2 result as 023 wrote it: 030 (authorization v3) converts it further, and its downgrade restores it exactly
    down = run_downgrade(db_file, V3_SCHEMA)
    assert down.returncode == 0, down.stdout + down.stderr

    conn = sqlite3.connect(db_file)
    assert dict(conn.execute("select id, user_type from users")) == {
        1: "admin", 2: "operator", 3: "admin", 4: "analyst", 5: "viewer"}
    assert assignments(conn) == {
        (1, "admin", "root", None, None, None),
        (2, "ops", "p:7", None, 7, None), (2, "ops", "p:8", None, 8, None), (2, "ops_view", "p:9", None, 9, None),
        (3, "mgr_system", "root", None, None, None), (3, "mgr_posts", "p:7", None, 7, None),
        (4, "sup", "root", None, None, None),
    }

    def held(role_name):
        return {name for (name,) in conn.execute(
            "select p.name from permissions p join role_permissions rp on rp.permission_id = p.id"
            " join roles r on r.id = rp.role_id where r.name = ?", (role_name,))}

    assert held("ops_view") == {"observation.view", "post.view"}
    assert held("mgr_system") == {"user.view", "media.monitor"}   # admin.true + media.view: storage monitoring
    assert held("mgr_posts") == {"observation.view", "media.view"}
    assert held("mgr") == {"user.view", "observation.view", "media.view"}   # admin.true left the custom role
    assert conn.execute("select display_name from roles where name = 'ops_view'").fetchone()[0] == \
        "Ops" + _DISPLAY_SUFFIX[_VIEW_PART]

    names = {name for (name,) in conn.execute("select name from permissions")}
    assert not names & {"admin.true", "post.access_all"} and "media.monitor" in names
    assert conn.execute("select count(*) from role_permissions where permission_id in (1, 2)").fetchone()[0] == 0
    assert {"user_roles_v1", "user_post_access_v1", "role_assignments", "authz_v2_migration_log"} <= tables(conn)
    assert not {"user_roles", "user_post_access"} & tables(conn)
    assert conn.execute("select count(*) from user_roles_v1").fetchone()[0] == 4
    assert conn.execute("select count(*) from user_post_access_v1").fetchone()[0] == 2
    assert {row[1]: row[3] for row in conn.execute("pragma table_info(users)")}["user_type"] == 1, "NOT NULL"

    audit = {user_id: json.loads(details) for user_id, details in conn.execute(
        "select resource_id, details from audit_logs where action = 'migrate' and resource_type = 'user'"
        " and details not like '%authorization_v3%'")}
    assert set(audit) == set(LEGACY_USERS)
    assert audit[2]["type"] == "operator"
    assert audit[2]["after"] == [{"role": "ops", "derived": False, "scope": "p:7"},
                                 {"role": "ops", "derived": False, "scope": "p:8"},
                                 {"role": "ops_view", "derived": True, "scope": "p:9"}]
    assert audit[2]["before"]["access"] == [{"post_id": 8, "can_write": True}, {"post_id": 9, "can_write": False}]
    assert audit[3]["differences"] == ["archived_records_need_archive"]
    assert audit[5]["after"] == [] and audit[5]["differences"] == ["no_permissions"]
    kinds = {kind for (kind,) in conn.execute("select kind from authz_v2_migration_log")}
    assert {"removed_permission", "removed_role_permission", "derived_role", "added_permission", "converted"} <= kinds
    assert conn.execute("select count(*) from authz_v2_migration_log where kind = 'converted'").fetchone()[0] == 1
    conn.close()

    # 023 really runs again (stamped back to 022): the converted database is recognised and left as it is
    rerun = rerun_023(db_file)
    assert "already converted" in rerun and "converting" not in rerun, rerun
    conn = sqlite3.connect(db_file)
    assert len(assignments(conn)) == 7
    assert migrate_audit_rows(conn) == len(LEGACY_USERS)
    conn.close()


def rerun_023(db_file: Path) -> str:
    """Stamps the database back to 022 and migrates to head again: 023 runs once more; its output"""
    conn = sqlite3.connect(db_file)
    conn.execute("update alembic_version set version_num = ?", (PRE_AUTHZ_REVISION,))
    conn.commit()
    conn.close()
    result = run_migrate_before_drop(db_file)
    assert result.returncode == 0, result.stdout + result.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select version_num from alembic_version").fetchone()[0] == BEFORE_LEGACY_DROP
    conn.close()
    return result.stdout + result.stderr


def migrate_audit_rows(conn) -> int:
    """The audit rows 023 wrote (030 writes one per user too, details under authorization_v3)"""
    return conn.execute("select count(*) from audit_logs where action = 'migrate'"
                        " and details not like '%authorization_v3%'").fetchone()[0]


@pytest.mark.slow
def test_a_rerun_finishes_the_renames_without_converting_again(tmp_path):
    """MySQL commits the conversion with the first RENAME. A rename that failed (no *_v1 at all) or a crash between
    the two renames leaves converted data under legacy table names: the converted marker in the log, not the *_v1
    tables, tells a rerun that the data is converted, and each legacy table still under its old name is renamed"""
    db_file = make_pre_authz_database(tmp_path)
    assert run_migrate_before_drop(db_file).returncode == 0
    assert run_downgrade(db_file, V3_SCHEMA).returncode == 0      # the v2 result, as 023 wrote it
    conn = sqlite3.connect(db_file)
    converted = assignments(conn)
    assert len(converted) == 7 and migrate_audit_rows(conn) == len(LEGACY_USERS)
    conn.close()

    for unrenamed in (("user_roles", "user_post_access"), ("user_post_access",)):
        conn = sqlite3.connect(db_file)
        for legacy in unrenamed:
            conn.execute(f"alter table {legacy}_v1 rename to {legacy}")
        conn.commit()
        conn.close()

        rerun = rerun_023(db_file)
        assert "already converted" in rerun and "converting" not in rerun, rerun
        assert run_downgrade(db_file, V3_SCHEMA).returncode == 0
        conn = sqlite3.connect(db_file)
        present = tables(conn)
        assert {"user_roles_v1", "user_post_access_v1"} <= present, (unrenamed, present)
        assert not {"user_roles", "user_post_access"} & present, (unrenamed, present)
        assert conn.execute("select count(*) from user_roles_v1").fetchone()[0] == 4
        assert conn.execute("select count(*) from user_post_access_v1").fetchone()[0] == 2
        assert assignments(conn) == converted and migrate_audit_rows(conn) == len(LEGACY_USERS)
        conn.close()

    # and the downgrade still restores from the *_v1 tables and the log (the marker goes with the log)
    down = run_downgrade(db_file, PRE_AUTHZ_REVISION)
    assert down.returncode == 0, down.stdout + down.stderr
    conn = sqlite3.connect(db_file)
    assert {"user_roles", "user_post_access"} <= tables(conn)
    assert not {"authz_v2_migration_log", "user_roles_v1", "user_post_access_v1"} & tables(conn)
    conn.close()


@pytest.mark.slow
def test_downgrade_restores_exactly(tmp_path):
    db_file = make_pre_authz_database(tmp_path)
    before = snapshot_tables(db_file)
    assert run_migrate_before_drop(db_file).returncode == 0

    down = run_downgrade(db_file, PRE_AUTHZ_REVISION)
    assert down.returncode == 0, down.stdout + down.stderr
    assert snapshot_tables(db_file) == before, "legacy rows, removed permissions and grants back, derived roles gone"
    conn = sqlite3.connect(db_file)
    assert not {"role_assignments", "authz_v2_migration_log", "user_roles_v1", "user_post_access_v1"} & tables(conn)
    assert "user_type" not in {row[1] for row in conn.execute("pragma table_info(users)")}
    conn.close()

    # and up again: the same conversion
    again = run_migrate_before_drop(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
    conn = sqlite3.connect(db_file)
    assert len(assignments(conn)) == 7
    conn.close()


@pytest.mark.slow
def test_fresh_install_chain(tmp_path):
    db_file = tmp_path / "fresh.db"
    result = run_migrate_before_drop(db_file)
    assert result.returncode == 0, result.stdout + result.stderr
    conn = sqlite3.connect(db_file)
    present = tables(conn)
    assert "role_assignments" in present and "user_roles" not in present and "user_post_access" not in present
    assert "user_type" in {row[1] for row in conn.execute("pragma table_info(users)")}
    unique = [row[1] for row in conn.execute("pragma index_list(role_assignments)") if row[2] == 1]
    assert any(set(c[2] for c in conn.execute(f"pragma index_info({name})")) == {"user_id", "role_id", "scope_key"}
               for name in unique)
    # the CHECK: never a group and a post at once
    conn.execute("insert into users (id, username, username_alias, is_active, is_deleted, created_at,"
                 " updated_at, user_type) values (1, 'u', 'U', 1, 0, ?, ?, 'viewer')", (PRE_AUTHZ_STAMP, PRE_AUTHZ_STAMP))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into role_assignments (user_id, role_id, scope_group_id, scope_post_id, scope_key,"
                     " created_at) values (1, 1, 1, 1, 'g:1', ?)", (PRE_AUTHZ_STAMP,))
    conn.rollback()
    conn.execute("update alembic_version set version_num = ?", (PRE_AUTHZ_REVISION,))
    conn.commit()
    conn.close()

    # 023 again on a converted database: nothing to convert, nothing renamed
    again = run_migrate_before_drop(db_file)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "already converted" in again.stdout + again.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select version_num from alembic_version").fetchone()[0] == BEFORE_LEGACY_DROP
    conn.close()


def _load_023():
    path = PROJECT_ROOT / "app" / "backend" / "migrations" / "versions" / "023_authorization_v2.py"
    spec = importlib.util.spec_from_file_location("migration_023", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_conversion_writes_only_root_and_post_nodes():
    """The frozen plan emits "root" and "p:<id>" only; anything else stops the migration instead of becoming an
    assignment with both scope ids NULL and a scope_key that is not the root"""
    scope_post_id = _load_023().scope_post_id
    assert scope_post_id("root") is None
    assert scope_post_id("p:7") == 7
    for node in ("g:3", "p:", "p:x", "p:-1", "post:7", "", "Root"):
        with pytest.raises(ValueError):
            scope_post_id(node)
