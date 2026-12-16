"""The version of the scope tree: the table scope_tree_changes (models/scope_tree_change.py, auth/tree_cache.py).

scope_tree_changes: id BIGINT UNSIGNED auto-increment, removed BIGINT UNSIGNED NOT NULL default 0, created_at
DATETIME(6) default the database clock in UTC (UTC_TIMESTAMP(6), like outbox_events). One row per transaction that
changes the scope tree (a post or a group inserted or deleted, a change of posts.group_id, posts.is_deleted,
scope_groups.parent_id, scope_groups.is_deleted or scope_groups.kind), written in that transaction by the
before_flush hook of the models. Every api process keeps the tree it read under the version of this table, MAX(id)
and COUNT(*) + SUM(removed) (the rows ever committed), and reads the tree again when it moves. The media worker
removes rows older than ten minutes, always keeping the newest, and adds one row whose removed counts them: delivery
data, never a record.

No foreign key and no index but the primary key: every insert would pay for each one, and the readers aggregate the
whole (small) table.

CONTRACT = False: a new table the previous release neither reads nor writes. While both run (a deploy overlap), a
change made by the previous release's code writes no row; the cache of the new code reads the tree again at least
every security.scope_tree_cache_seconds (60) anyway.

The table is listed in TABLES_OWNED_BY_LATER_REVISIONS of 002_sync_schema and the create is guarded with an inspector
check: where it exists already (a database built with create_all, a second run) it is left as it is.

Rule for later migrations: a migration that changes posts.group_id, posts.is_deleted, scope_groups.parent_id,
scope_groups.is_deleted or scope_groups.kind (or inserts or deletes posts or scope groups) inserts one row into
scope_tree_changes in the same migration. The before_flush hook does not run in a migration, and without the row every
api process keeps its tree until security.scope_tree_cache_seconds has passed (RELEASE.md, "Release rules for
developers").

Downgrade drops the table: its rows only tell the caches that the tree changed.

Revision ID: 044_scope_tree_changes
Revises: 043_drop_legacy_tables
Create Date: 2026-12-16
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "044_scope_tree_changes"
down_revision = "043_drop_legacy_tables"
branch_labels = None
depends_on = None

CONTRACT = False

TABLE = "scope_tree_changes"


def _log(message: str) -> None:
    print(f"[044_scope_tree_changes] {message}")


def upgrade() -> None:
    if TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        _log(f"{TABLE} exists already, left as it is")
        return
    _log(f"creating {TABLE}")
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite").with_variant(
            mysql.BIGINT(unsigned=True), "mysql").with_variant(mysql.BIGINT(unsigned=True), "mariadb"),
            primary_key=True, autoincrement=True),
        sa.Column("removed", sa.BigInteger().with_variant(sa.Integer(), "sqlite").with_variant(
            mysql.BIGINT(unsigned=True), "mysql").with_variant(mysql.BIGINT(unsigned=True), "mariadb"),
            nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql").with_variant(
            mysql.DATETIME(fsp=6), "mariadb"), nullable=False,
            server_default=sa.text("(UTC_TIMESTAMP(6))") if op.get_bind().dialect.name in ("mysql", "mariadb")
            else sa.text("CURRENT_TIMESTAMP")),
        mysql_engine="InnoDB",
    )


def downgrade() -> None:
    if TABLE not in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    count = op.get_bind().execute(sa.text(f"select count(*) from {TABLE}")).scalar()
    _log(f"dropping {TABLE} ({count} rows: versions of the scope tree, nothing else is lost)")
    op.drop_table(TABLE)
