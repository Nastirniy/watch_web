"""Audit rows name the workspace: audit_logs.workspace_key (the node the client worked in, X-Workspace) with its index.

workspace_key: VARCHAR(24) null, a scope key of the same form as scope_key ("root", "g:<id>", "p:<id>"), index
ix_audit_logs_workspace_key. Rows written before this revision, and rows of a request without the header, keep null.
The workspace is independent of scope_*: scope is where the event happened, the workspace is where the client was
working when it asked.

CONTRACT = False: a nullable column nothing older reads or writes. The previous release's code runs on this schema
unchanged: its writer leaves the column null and its reads select only the columns of its own model.

Guarded with inspector checks, each object on its own: a fresh install built by 002_sync_schema from the models has the
column and its index already (002 adds a missing column only, never a missing index of an existing table).

Downgrade drops the index and the column: the workspace of every row is lost, every other column stays.

Revision ID: 042_audit_workspace
Revises: 041_places
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa

revision = "042_audit_workspace"
down_revision = "041_places"
branch_labels = None
depends_on = None

CONTRACT = False

TABLE = "audit_logs"
COLUMN = "workspace_key"
INDEX = "ix_audit_logs_workspace_key"


def _log(message: str) -> None:
    print(f"[042_audit_workspace] {message}")


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def _indexes() -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(TABLE)}


def upgrade() -> None:
    if TABLE not in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    if COLUMN not in _columns():
        _log(f"adding column {TABLE}.{COLUMN}")
        with op.batch_alter_table(TABLE) as batch:
            batch.add_column(sa.Column(COLUMN, sa.String(length=24), nullable=True))
    if INDEX not in _indexes():
        _log(f"creating index {INDEX}")
        op.create_index(INDEX, TABLE, [COLUMN])


def downgrade() -> None:
    if TABLE not in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    if INDEX in _indexes():
        op.drop_index(INDEX, table_name=TABLE)
    if COLUMN in _columns():
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)
