"""Idempotency keys: the table idempotency_keys (API.md "Creating an observation").

idempotency_keys: id INT auto-increment, user_id INT (who sent the key; no foreign key, an actor column since 028),
operation VARCHAR(48) (the operationId of the route, create_observation), key_hash VARCHAR(64) (sha256 hex of the
Idempotency-Key header: the collation utf8mb4_unicode_ci would make two keys differing only by case one),
request_hash VARCHAR(64) (sha256 hex of the request as the client sent it), resource_id INT (what the first request
created), created_at DATETIME. One unique index uq_idempotency_keys_user_operation_key (user_id, operation,
key_hash): a repeat of a create is recognised by it, nothing reads the table otherwise (the cleanup walks the
primary key).

A row is written in the transaction of the create (services/idempotency.py) and deleted after a day by the media
worker: delivery data, never a record.

CONTRACT = False: a new table nothing older reads or writes; the previous release runs on this schema unchanged.

The table is listed in TABLES_OWNED_BY_LATER_REVISIONS of 002_sync_schema and the create is guarded with an inspector
check: where it exists already (a database built with create_all, a second run) it is left as it is.

Downgrade drops the table: its rows only make a retry within a day answer the first result.

Revision ID: 038_idempotency_keys
Revises: 037_outbox_events
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa

revision = "038_idempotency_keys"
down_revision = "037_outbox_events"
branch_labels = None
depends_on = None

CONTRACT = False

TABLE = "idempotency_keys"
INDEX = "uq_idempotency_keys_user_operation_key"


def _log(message: str) -> None:
    print(f"[038_idempotency_keys] {message}")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if TABLE in set(inspector.get_table_names()):
        # The unique index is what keeps two concurrent creates with one key to one observation: a table that exists
        # already without it (made by hand, a partial run) gets it; its columns are left as they are
        if INDEX in {index["name"] for index in inspector.get_indexes(TABLE)}:
            _log(f"{TABLE} exists already with its unique index, left as it is")
        else:
            _log(f"{TABLE} exists already without its unique index, creating the index")
            op.create_index(INDEX, TABLE, ["user_id", "operation", "key_hash"], unique=True)
        return
    _log(f"creating {TABLE}")
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("operation", sa.String(length=48), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        mysql_engine="InnoDB",
    )
    op.create_index(INDEX, TABLE, ["user_id", "operation", "key_hash"], unique=True)


def downgrade() -> None:
    if TABLE not in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    count = op.get_bind().execute(sa.text(f"select count(*) from {TABLE}")).scalar()
    _log(f"dropping {TABLE} ({count} rows: a retry of those creates within the day would create again)")
    op.drop_table(TABLE)
