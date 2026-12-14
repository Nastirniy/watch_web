"""Drop the tables of the old authorization models and the unused export_jobs, after a full copy into audit rows.

Dropped, each only when it exists (a fresh install never had the *_v1 tables; one from the models of this revision
has no export_jobs):
- user_roles_v1, user_post_access_v1: the legacy user_roles and user_post_access, kept by 023 for its downgrade;
- authz_v2_migration_log (023), authz_v3_migration_log (029, written by 030), builtin_roles_migration_log (022): what
  the downgrades of those revisions restore from;
- export_jobs: the table of the ExportJob model, which nothing ever read or wrote (the model is removed).

Before its drop every table gets a full copy of its rows in the audit log, event migration.table_drop (category system,
always written: the only copy of rows removed for good; enums/audit.py), written raw with frozen columns like every
audit row of a migration: params {table_name, revision, row_count, part, part_count}, old_values {columns, rows}, every
column of every row in primary key order (dates as ISO 8601 text, JSON columns as objects). One row per table; a table
whose copy would pass PART_BYTES of JSON is split into several rows (part 1..part_count, each with its share of the
rows, at least one), so no audit row is larger than about 1 MB (max_allowed_packet, and the audit list and export read
whole rows). An empty table gets one row with no rows. MariaDB commits the copy with the DROP that follows it (DDL
commits implicitly); a run that stopped after a copy and before its drop writes that table's copy once more.

CONTRACT = True, min_code_head = 039_user_home_group, the value 039 left (040 to 042 are expand revisions): every code
head the schema admits already runs without these tables. The role delete reads user_roles_v1 only when it exists
(legacy_holder_rows guards with has_table since 022, "a fresh install has no user_roles_v1"), and nothing reads
export_jobs or the logs outside the downgrades of 022, 023 and 030. A rollback by tag to a release at 039 or later
keeps working.

Downgrade: creates the dropped tables again, EMPTY, with their schema at drop time (the rows are in the audit rows of
this revision, not put back). A downgrade further, below 030, 023 or 022, then finds empty logs and restores nothing
(030: "not converted: nothing to restore"; 023: the legacy tables come back empty): such a downgrade needs the
pre-upgrade backup (BACKUPS.md).

Revision ID: 043_drop_legacy_tables
Revises: 042_audit_workspace
Create Date: 2026-12-15
"""
import json
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Dict, List

from alembic import op
import sqlalchemy as sa

from app.backend.migrations.support.compat import set_min_code_head

revision = "043_drop_legacy_tables"
down_revision = "042_audit_workspace"
branch_labels = None
depends_on = None

CONTRACT = True

USER_ROLES_V1 = "user_roles_v1"
POST_ACCESS_V1 = "user_post_access_v1"
AUTHZ_V2_LOG = "authz_v2_migration_log"
AUTHZ_V3_LOG = "authz_v3_migration_log"
BUILTIN_ROLES_LOG = "builtin_roles_migration_log"
EXPORT_JOBS = "export_jobs"
DROPPED = (USER_ROLES_V1, POST_ACCESS_V1, AUTHZ_V2_LOG, AUTHZ_V3_LOG, BUILTIN_ROLES_LOG, EXPORT_JOBS)
# Columns that hold JSON: MariaDB reflects JSON as LONGTEXT, so their values arrive as text and are parsed back
JSON_COLUMNS = {AUTHZ_V2_LOG: {"data"}, AUTHZ_V3_LOG: {"data"}, BUILTIN_ROLES_LOG: {"data"},
                EXPORT_JOBS: {"post_ids", "signal_type_ids"}}
PART_BYTES = 1_000_000

# The audit row, frozen: the catalog event migration.table_drop at this revision (enums/audit.py)
EVENT, CATEGORY, RESOURCE_TYPE, ACTION = "migration.table_drop", "system", "migration", "table_drop"
AUDIT = sa.table(
    "audit_logs", sa.column("event", sa.String), sa.column("category", sa.String), sa.column("action", sa.String),
    sa.column("resource_type", sa.String), sa.column("params", sa.JSON), sa.column("old_values", sa.JSON),
    sa.column("success", sa.Boolean), sa.column("created_at", sa.DateTime),
)


def _log(message: str) -> None:
    print(f"[043_drop_legacy_tables] {message}")


def _tables() -> set:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _plain(value: Any, is_json: bool) -> Any:
    """A column value as JSON holds it"""
    if is_json and isinstance(value, (str, bytes)):
        return json.loads(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    return value


def _rows(name: str) -> tuple:
    """(column names, every row as a dict) of the table, in primary key order"""
    bind = op.get_bind()
    table = sa.Table(name, sa.MetaData(), autoload_with=bind, resolve_fks=False)
    columns = [column.name for column in table.columns]
    order = list(table.primary_key.columns) or list(table.columns)
    json_columns = JSON_COLUMNS.get(name, set())
    rows = [{column: _plain(value, column in json_columns) for column, value in row.items()}
            for row in bind.execute(sa.select(table).order_by(*order)).mappings()]
    return columns, rows


def _parts(rows: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """The rows in parts of at most PART_BYTES of JSON each (a part holds at least one row); one empty part for none"""
    parts: List[List[Dict[str, Any]]] = [[]]
    size = 0
    for row in rows:
        length = len(json.dumps(row, default=str)) + 1  # as the JSON column stores it: \uXXXX for non-ASCII
        if parts[-1] and size + length > PART_BYTES:
            parts.append([])
            size = 0
        parts[-1].append(row)
        size += length
    return parts


def _copy(name: str) -> None:
    columns, rows = _rows(name)
    parts = _parts(rows)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for number, part in enumerate(parts, start=1):
        op.get_bind().execute(AUDIT.insert().values(
            event=EVENT, category=CATEGORY, action=ACTION, resource_type=RESOURCE_TYPE, success=True, created_at=now,
            params={"table_name": name, "revision": revision, "row_count": len(rows), "part": number,
                    "part_count": len(parts)},
            old_values={"columns": columns, "rows": part},
        ))
    _log(f"copied {len(rows)} row(s) of {name} into {len(parts)} audit row(s)")


def upgrade() -> None:
    tables = _tables()
    for name in DROPPED:
        if name not in tables:
            continue
        _copy(name)
        _log(f"dropping {name}")
        op.drop_table(name)
    # the value 039 set: this revision leaves it as it is (the module docstring)
    set_min_code_head(op, "039_user_home_group")


# ---------------------------------------------------------------------------------------------------- downgrade
def _log_table(name: str) -> None:
    """The log of 022, 023 and 029 (kind, ref_id, data), as they created it"""
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("ref_id", sa.Integer(), nullable=True),
        sa.Column("data", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    """The dropped tables, empty: user_roles_v1 and user_post_access_v1 as 023 left them (the legacy tables renamed,
    their constraint and index names kept), the logs as 022 / 023 / 029 created them, export_jobs as the ExportJob
    model of 042 declared it"""
    tables = _tables()
    if USER_ROLES_V1 not in tables:
        _log(f"creating {USER_ROLES_V1} (empty)")
        op.create_table(
            USER_ROLES_V1,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("role_id", sa.Integer(), sa.ForeignKey("roles.id"), nullable=False),
            sa.Column("assigned_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("user_id", "role_id", name="uq_user_roles_user_role"),
        )
        op.create_index("ix_user_roles_user_id", USER_ROLES_V1, ["user_id"])
        op.create_index("ix_user_roles_role_id", USER_ROLES_V1, ["role_id"])
    if POST_ACCESS_V1 not in tables:
        _log(f"creating {POST_ACCESS_V1} (empty)")
        op.create_table(
            POST_ACCESS_V1,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id"), nullable=False),
            sa.Column("can_write", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("user_id", "post_id", name="uq_user_post_access_user_post"),
        )
        op.create_index("ix_user_post_access_post_id", POST_ACCESS_V1, ["post_id"])
        op.create_index("ix_user_post_access_user_id", POST_ACCESS_V1, ["user_id"])
    for name in (AUTHZ_V2_LOG, AUTHZ_V3_LOG, BUILTIN_ROLES_LOG):
        if name not in tables:
            _log(f"creating {name} (empty)")
            _log_table(name)
    if EXPORT_JOBS not in tables:
        _log(f"creating {EXPORT_JOBS} (empty)")
        op.create_table(
            EXPORT_JOBS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("job_type", sa.String(length=20), nullable=False),
            sa.Column("date_from", sa.DateTime(), nullable=True),
            sa.Column("date_to", sa.DateTime(), nullable=True),
            sa.Column("post_ids", sa.JSON(), nullable=True),
            sa.Column("signal_type_ids", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(length=15), nullable=False),
            sa.Column("output_filename", sa.String(length=255), nullable=True),
            sa.Column("error_message", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
        )
        for column in ("user_id", "job_type", "status", "created_at", "expires_at"):
            op.create_index(f"ix_{EXPORT_JOBS}_{column}", EXPORT_JOBS, [column])
    set_min_code_head(op, "039_user_home_group")    # the value before this revision
