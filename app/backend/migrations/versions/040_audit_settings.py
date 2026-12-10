"""Audit settings: the table audit_settings (the switch and the retention of every audit category).

audit_settings: category VARCHAR(24) primary key (enums/audit.py AuditCategory), enabled BOOL, retention_days INT
null, updated_at DATETIME null, updated_by INT null (who changed the row; no foreign key, an actor column since 028).
No index but the primary key: the table has at most one row per category. Seeding inserts the rows (every category
on, no retention); a category without a row is on.

CONTRACT = False: a new table nothing older reads or writes. The previous release's code runs on this schema
unchanged: it writes every category whatever the switches say (a rollback switches everything back on), serves the
rows of the new events audit.* as legacy.unknown, as it does the database.restore / database.undo_restore rows a
restore by the newer release wrote (their new param reapplied_purge_count: the older params model forbids a member
it does not know), and its start accepts the permissions a newer release added to a built-in role
(check_authorization_catalog allow_extra). The audit purge is the one tool that does not run across releases: it
needs the database at the head of its own code (bootstrap/schema_range.py, role audit-purge).

The table is listed in TABLES_OWNED_BY_LATER_REVISIONS of 002_sync_schema and the create is guarded with an inspector
check: where it exists already (a database built with create_all, a second run) it is left as it is.

Downgrade drops the table: the switches and retention periods are lost, every category is written again and no
retention run removes anything.

Revision ID: 040_audit_settings
Revises: 039_user_home_group
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "040_audit_settings"
down_revision = "039_user_home_group"
branch_labels = None
depends_on = None

CONTRACT = False

TABLE = "audit_settings"


def _log(message: str) -> None:
    print(f"[040_audit_settings] {message}")


def upgrade() -> None:
    if TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        _log(f"{TABLE} exists already, left as it is")
        return
    _log(f"creating {TABLE}")
    op.create_table(
        TABLE,
        sa.Column("category", sa.String(length=24), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("retention_days", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        mysql_engine="InnoDB",
    )


def downgrade() -> None:
    if TABLE not in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    count = op.get_bind().execute(sa.text(f"select count(*) from {TABLE}")).scalar()
    _log(f"dropping {TABLE} ({count} rows: every category is written again and nothing is removed by retention)")
    op.drop_table(TABLE)
