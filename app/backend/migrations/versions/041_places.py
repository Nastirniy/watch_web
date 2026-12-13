"""Places: the places dictionary (every unit of the administrative-territorial division, oblast to village) and the
editions of the codifier that were loaded, plus posts.place_id (nullable foreign key to places).

places: a tree (parent_id) with the four ancestors denormalised, the KATOTTG code (unique, null for a place added by
hand), manual_key (null for codifier rows, "<parent_id or 0>:<name_search>" for a manual one: its unique index stops
two requests creating the same name; MariaDB has no partial index and a NULL never collides). name_search and
manual_key are compared exactly (utf8mb4_bin on MySQL / MariaDB): the database's default collation would equate letters
of the Ukrainian alphabet. place_editions: one row per loaded file, file_sha256 unique, with the lease of a running load
(claim_token, claimed_until), loaded_at null while it is pending and abandoned_at. Existing posts stay unbound (place_id null).

CONTRACT = False: new tables and a nullable column. The previous release's code runs on this schema unchanged: it
never reads or writes them and its post rows simply carry a column it does not know.

Guarded with inspector checks, each object on its own: a fresh install built by 002_sync_schema from the models has
posts.place_id and its index already, and may have created it without the foreign key (002 adds a missing column
only). Both tables are listed in TABLES_OWNED_BY_LATER_REVISIONS of 002 (it creates places first when it creates
posts, which refers to it).

Downgrade drops posts.place_id (foreign key, index, column) and both tables: the dictionary and every binding of a
post to a place are lost; region and city were never changed.

Revision ID: 041_places
Revises: 040_audit_settings
Create Date: 2026-12-13
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "041_places"
down_revision = "040_audit_settings"
branch_labels = None
depends_on = None

CONTRACT = False

PLACES = "places"
EDITIONS = "place_editions"
POSTS = "posts"
COLUMN = "place_id"
POST_INDEX = "ix_posts_place_id"
FK_NAME = "fk_posts_place_id_places"

# (name, columns, unique)
PLACES_INDEXES = (
    ("uq_places_code", ["code"], True),
    ("uq_places_manual_key", ["manual_key"], True),
    ("ix_places_name_search", ["name_search"], False),
    ("ix_places_parent_id", ["parent_id"], False),
    ("ix_places_oblast_level", ["oblast_id", "level"], False),
    ("ix_places_raion_id", ["raion_id"], False),
    ("ix_places_hromada_id", ["hromada_id"], False),
    ("ix_places_settlement_id", ["settlement_id"], False),
)
EDITIONS_INDEXES = (("uq_place_editions_file_sha256", ["file_sha256"], True),)


def _exact(length: int) -> sa.types.TypeEngine:
    """A VARCHAR compared exactly on MySQL / MariaDB (utf8mb4_bin), like models/place.py exact_text: the default
    collation of the database (utf8mb4_unicode_ci) equates letters of the Ukrainian alphabet with others"""
    return sa.String(length).with_variant(mysql.VARCHAR(length, collation="utf8mb4_bin"), "mysql", "mariadb")


def _log(message: str) -> None:
    print(f"[041_places] {message}")


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _ensure_indexes(table: str, indexes: tuple) -> None:
    for name, columns, unique in indexes:
        if name not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}:
            _log(f"creating index {name}")
            op.create_index(name, table, columns, unique=unique)


def upgrade() -> None:
    if PLACES not in _tables():
        _log(f"creating {PLACES}")
        op.create_table(
            PLACES,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("code", sa.String(length=19), nullable=True),
            sa.Column("level", sa.String(length=16), nullable=False),
            sa.Column("category", sa.String(length=1), nullable=True),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("name_search", _exact(255), nullable=False),
            sa.Column("parent_id", sa.Integer(), sa.ForeignKey("places.id"), nullable=True),
            sa.Column("oblast_id", sa.Integer(), nullable=True),
            sa.Column("raion_id", sa.Integer(), nullable=True),
            sa.Column("hromada_id", sa.Integer(), nullable=True),
            sa.Column("settlement_id", sa.Integer(), nullable=True),
            sa.Column("latitude", sa.Numeric(9, 6), nullable=True),
            sa.Column("longitude", sa.Numeric(9, 6), nullable=True),
            sa.Column("source", sa.String(length=10), nullable=False),
            sa.Column("manual_key", _exact(300), nullable=True),
            sa.Column("edition_id", sa.Integer(), nullable=True),
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("created_by", sa.Integer(), nullable=True),
            mysql_engine="InnoDB",
        )
    _ensure_indexes(PLACES, PLACES_INDEXES)

    if EDITIONS not in _tables():
        _log(f"creating {EDITIONS}")
        op.create_table(
            EDITIONS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("order_number", sa.String(length=32), nullable=False),
            sa.Column("edition_date", sa.Date(), nullable=False),
            sa.Column("file_name", sa.String(length=255), nullable=False),
            sa.Column("file_sha256", sa.String(length=64), nullable=False),
            sa.Column("loaded_at", sa.DateTime(), nullable=True),
            sa.Column("claim_token", sa.String(length=32), nullable=True),
            sa.Column("claimed_until", sa.DateTime(), nullable=True),
            sa.Column("abandoned_at", sa.DateTime(), nullable=True),
            sa.Column("counts", sa.JSON(), nullable=False),
            mysql_engine="InnoDB",
        )
    _ensure_indexes(EDITIONS, EDITIONS_INDEXES)

    if POSTS not in _tables():
        return
    inspector = sa.inspect(op.get_bind())
    if COLUMN not in {c["name"] for c in inspector.get_columns(POSTS)}:
        _log(f"adding column {POSTS}.{COLUMN} with its foreign key")
        with op.batch_alter_table(POSTS) as batch:
            batch.add_column(sa.Column(COLUMN, sa.Integer(), nullable=True))
            batch.create_foreign_key(FK_NAME, PLACES, [COLUMN], ["id"])
    elif not any(COLUMN in fk["constrained_columns"] for fk in inspector.get_foreign_keys(POSTS)):
        _log(f"adding the foreign key of {POSTS}.{COLUMN}")
        with op.batch_alter_table(POSTS) as batch:
            batch.create_foreign_key(FK_NAME, PLACES, [COLUMN], ["id"])
    if POST_INDEX not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(POSTS)}:
        _log(f"creating index {POST_INDEX}")
        op.create_index(POST_INDEX, POSTS, [COLUMN])


def downgrade() -> None:
    """Order matters on MySQL: the foreign key needs the index of its column, so the constraint goes first, then the
    index, then the column, then the tables the constraint pointed at."""
    inspector = sa.inspect(op.get_bind())
    if POSTS in inspector.get_table_names():
        fk_names = [
            fk["name"] for fk in inspector.get_foreign_keys(POSTS)
            if COLUMN in fk["constrained_columns"] and fk.get("name")
        ]
        if fk_names:
            with op.batch_alter_table(POSTS) as batch:
                for name in fk_names:
                    batch.drop_constraint(name, type_="foreignkey")
        if POST_INDEX in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(POSTS)}:
            op.drop_index(POST_INDEX, table_name=POSTS)
        if COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(POSTS)}:
            with op.batch_alter_table(POSTS) as batch:
                batch.drop_column(COLUMN)
    for table in (EDITIONS, PLACES):
        if table in sa.inspect(op.get_bind()).get_table_names():
            op.drop_table(table)
