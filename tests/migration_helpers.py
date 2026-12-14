"""Helpers of the migration tests: run the migrations of a sqlite file, rewind it, and the pre-authorization database"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import sqlalchemy as sa

from tests.paths import PROJECT_ROOT

HEAD = "043_drop_legacy_tables"
# The last revision with the tables of the old authorization models and the logs the downgrades of 022, 023 and 030
# restore from (043 drops them after copying their rows into audit rows): the history of those revisions, their exact
# downgrades included, is tested up to here
BEFORE_LEGACY_DROP = "042_audit_workspace"


def run_migrate(db_file: Path, cwd: Path = PROJECT_ROOT) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["WATCH_WEB_ALEMBIC_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "app.backend.cli.migrations_manager", "migrate"],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
    )


def run_upgrade(db_file: Path, revision: str) -> subprocess.CompletedProcess:
    """Plain alembic upgrade of the sqlite file to revision (run_migrate goes to head)"""
    env = dict(os.environ)
    env["WATCH_WEB_ALEMBIC_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    code = ("import sys; from alembic import command; "
            "from app.backend.cli.migrations_manager import get_alembic_config; "
            "command.upgrade(get_alembic_config(), sys.argv[1])")
    return subprocess.run([sys.executable, "-c", code, revision],
                          cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=300)


def run_migrate_before_drop(db_file: Path) -> subprocess.CompletedProcess:
    """run_migrate for the history tests of 010 to 031: up to BEFORE_LEGACY_DROP, where the logs and *_v1 tables
    their exact downgrades and reruns read are still there"""
    return run_upgrade(db_file, BEFORE_LEGACY_DROP)


def run_downgrade(db_file, revision):
    env = dict(os.environ)
    env["WATCH_WEB_ALEMBIC_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "app.backend.cli.migrations_manager", "downgrade", revision],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=300,
    )


def rewind_revision(conn: sqlite3.Connection, revision: str) -> None:
    conn.execute("delete from alembic_version")
    conn.execute("insert into alembic_version values (?)", (revision,))
    conn.commit()


PRE_AUTHZ_REVISION = "022_builtin_roles"
PRE_AUTHZ_STAMP = "2026-01-01 00:00:00"
LEGACY_PERMISSIONS = {
    1: "admin.true", 2: "post.access_all", 3: "observation.view", 4: "observation.create",
    5: "observation.update", 6: "post.view", 7: "user.view", 8: "media.view", 9: "audit.view",
}
LEGACY_ROLES = {   # id: (name, builtin_key, permission ids)
    1: ("admin", "admin", list(LEGACY_PERMISSIONS)),
    2: ("ops", None, [3, 4, 5, 6]),
    3: ("mgr", None, [1, 7, 3, 8]),
    4: ("sup", None, [2, 3]),
}
LEGACY_POSTS = (7, 8, 9)
LEGACY_USERS = {   # id: (username, home post, role ids, access rows (post, can_write))
    1: ("chief", None, [1], []),
    2: ("oper", 7, [2], [(8, 1), (9, 0)]),
    3: ("manager", 7, [3], []),
    4: ("super", None, [4], []),
    5: ("nobody", 8, [], []),
}
LEGACY_TABLES = ("permissions", "roles", "role_permissions", "users", "user_roles", "user_post_access")


def make_pre_authz_database(tmp_path: Path) -> Path:
    """A database at 022 with the legacy data above (fresh install, downgraded, then filled)"""
    db_file = tmp_path / "authz.db"
    first = run_migrate(db_file)
    assert first.returncode == 0, first.stdout + first.stderr
    down = run_downgrade(db_file, PRE_AUTHZ_REVISION)
    assert down.returncode == 0, down.stdout + down.stderr

    conn = sqlite3.connect(db_file)
    assert conn.execute("select version_num from alembic_version").fetchone()[0] == PRE_AUTHZ_REVISION
    conn.executemany("insert into permissions (id, name, display_name, description) values (?, ?, ?, '')",
                     [(pid, name, name.upper()) for pid, name in LEGACY_PERMISSIONS.items()])
    for role_id, (name, key, permission_ids) in LEGACY_ROLES.items():
        conn.execute("insert into roles (id, name, display_name, description, created_at, updated_at, is_deleted,"
                     " builtin_key) values (?, ?, ?, null, ?, ?, 0, ?)", (role_id, name, name.title(), PRE_AUTHZ_STAMP, PRE_AUTHZ_STAMP, key))
        conn.executemany("insert into role_permissions (role_id, permission_id) values (?, ?)",
                         [(role_id, pid) for pid in permission_ids])
    for post_id in LEGACY_POSTS:
        conn.execute("insert into posts (id, name, code, is_active, is_deleted, created_at, updated_at)"
                     " values (?, ?, ?, 1, 0, ?, ?)", (post_id, f"Post {post_id}", f"P{post_id}", PRE_AUTHZ_STAMP, PRE_AUTHZ_STAMP))
    for user_id, (username, home, role_ids, rows) in LEGACY_USERS.items():
        conn.execute(
            "insert into users (id, pki_certificate_cn_hash, pki_certificate_serial_hash, pki_certificate_fingerprint_hash,"
            " username, username_alias, is_active, post_id, is_deleted, created_at, updated_at)"
            " values (?, ?, ?, ?, ?, ?, 1, ?, 0, ?, ?)",
            (user_id, f"cn{user_id}", f"sn{user_id}", f"fp{user_id}", username, username.title(), home, PRE_AUTHZ_STAMP, PRE_AUTHZ_STAMP))
        conn.executemany("insert into user_roles (user_id, role_id, assigned_at) values (?, ?, ?)",
                         [(user_id, role_id, PRE_AUTHZ_STAMP) for role_id in role_ids])
        conn.executemany("insert into user_post_access (user_id, post_id, can_write, created_at) values (?, ?, ?, ?)",
                         [(user_id, post_id, can_write, PRE_AUTHZ_STAMP) for post_id, can_write in rows])
    conn.commit()
    conn.close()
    return db_file


def snapshot_tables(db_file: Path) -> Dict[str, List[dict]]:
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    rows = {table: [dict(row) for row in conn.execute(f"select * from {table} order by id")] for table in LEGACY_TABLES}
    conn.close()
    return rows


async def set_database_revision(engine, revision: str) -> None:
    """Write alembic_version of the test database (the tests create their tables from the models: there is none)"""
    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
        await conn.execute(sa.text("DELETE FROM alembic_version"))
        await conn.execute(sa.text("INSERT INTO alembic_version VALUES (:v)"), {"v": revision})
