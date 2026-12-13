"""041_places: the places dictionary, the codifier editions and posts.place_id.

An expand migration (CONTRACT = False). A fresh install gets the tables from 002 (listed in
TABLES_OWNED_BY_LATER_REVISIONS) and 041 leaves them as they are; every object (table, column, foreign key, each
index) is guarded on its own.
"""
import sqlite3
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from app.backend.migrations.support.policy import check_revision_source
from app.backend.models.place import Place, PlaceEdition
from app.backend.utils.columns import table_of
from tests.migration_helpers import HEAD, run_downgrade, run_migrate
from tests.paths import BACKEND_DIR, PROJECT_ROOT

REVISION = "041_places"
PREVIOUS = "040_audit_settings"
PLACE_INDEXES = {
    "uq_places_code", "uq_places_manual_key", "ix_places_name_search", "ix_places_parent_id", "ix_places_oblast_level",
    "ix_places_raion_id", "ix_places_hromada_id", "ix_places_settlement_id",
}
NOW = "2026-12-13 10:00:00"


def tables(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    conn.close()
    return names


def indexes(db_file: Path, table: str) -> set:
    conn = sqlite3.connect(db_file)
    names = {row[1] for row in conn.execute(f"pragma index_list({table})")}
    conn.close()
    return names


def post_foreign_keys(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    found = {(row[3], row[2]) for row in conn.execute("pragma foreign_key_list(posts)")}
    conn.close()
    return found


def insert_place(conn: sqlite3.Connection, name: str, **values: object) -> None:
    row = {"level": "settlement", "name": name, "name_search": name.lower(), "source": "manual", "is_deleted": 0,
           "created_at": NOW, "updated_at": NOW, **values}
    conn.execute(f"insert into places ({', '.join(row)}) values ({', '.join('?' for _ in row)})", list(row.values()))


def test_041_is_an_expand_migration_and_owns_its_tables():
    scripts = ScriptDirectory(str(PROJECT_ROOT / "app" / "backend" / "migrations"))
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS
    assert scripts.get_current_head() == HEAD       # 041 is no longer the head (042_audit_workspace follows)
    assert scripts.get_revision(HEAD).down_revision == REVISION
    text = (BACKEND_DIR / "migrations" / "versions" / f"{REVISION}.py").read_text(encoding="utf-8")
    assert "\nCONTRACT = False\n" in text
    assert check_revision_source(text) == []
    owned = (BACKEND_DIR / "migrations" / "versions" / "002_sync_schema_with_models.py").read_text(encoding="utf-8")
    assert '"places",  # 041_places' in owned and '"place_editions",  # 041_places' in owned


def test_the_models_and_the_migration_agree_on_the_indexes():
    assert {index.name for index in table_of(Place).indexes} == PLACE_INDEXES
    assert {column.name for column in table_of(PlaceEdition).columns} == {
        "id", "order_number", "edition_date", "file_name", "file_sha256", "loaded_at", "claim_token", "claimed_until",
        "abandoned_at", "counts"}


def test_fresh_install_down_and_up_again(tmp_path):
    db_file = tmp_path / "places.db"
    first = run_migrate(db_file)
    assert first.returncode == 0, first.stdout + first.stderr
    assert {"places", "place_editions"} <= tables(db_file)
    assert PLACE_INDEXES <= indexes(db_file, "places")
    assert "uq_place_editions_file_sha256" in indexes(db_file, "place_editions")
    assert "ix_posts_place_id" in indexes(db_file, "posts")
    assert ("place_id", "places") in post_foreign_keys(db_file)

    conn = sqlite3.connect(db_file)
    # manual rows: the same name under the same parent is refused, codifier rows (no manual_key) may repeat a name
    insert_place(conn, "Petrivka", manual_key="0:petrivka")
    insert_place(conn, "Kamianka", code="UA05020010020022222")
    insert_place(conn, "Kamianka", code="UA05020020010044444")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        insert_place(conn, "Petrivka again", manual_key="0:petrivka")
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        insert_place(conn, "Other", code="UA05020010020022222")
    conn.rollback()
    conn.close()

    second = run_migrate(db_file)
    assert second.returncode == 0, second.stdout + second.stderr
    conn = sqlite3.connect(db_file)
    assert conn.execute("select count(*) from places").fetchone() == (3,), "a second run leaves the rows as they are"
    conn.close()


def test_down_drops_the_column_and_the_tables_then_up_builds_them_again(tmp_path):
    db_file = tmp_path / "places.db"
    assert run_migrate(db_file).returncode == 0
    down = run_downgrade(db_file, PREVIOUS)
    assert down.returncode == 0, down.stdout + down.stderr
    assert not {"places", "place_editions"} & tables(db_file)
    conn = sqlite3.connect(db_file)
    assert "place_id" not in {row[1] for row in conn.execute("pragma table_info(posts)")}
    conn.close()
    assert "ix_posts_place_id" not in indexes(db_file, "posts")
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    assert PLACE_INDEXES <= indexes(db_file, "places")
    assert ("place_id", "places") in post_foreign_keys(db_file)


def test_a_column_that_002_added_without_its_foreign_key_gets_the_key_and_the_index(tmp_path):
    db_file = tmp_path / "places.db"
    assert run_migrate(db_file).returncode == 0
    assert run_downgrade(db_file, PREVIOUS).returncode == 0
    conn = sqlite3.connect(db_file)
    conn.execute("alter table posts add column place_id integer")      # what a column sync does: no key, no index
    conn.commit()
    conn.close()
    assert ("place_id", "places") not in post_foreign_keys(db_file)
    up = run_migrate(db_file)
    assert up.returncode == 0, up.stdout + up.stderr
    assert ("place_id", "places") in post_foreign_keys(db_file)
    assert "ix_posts_place_id" in indexes(db_file, "posts")
