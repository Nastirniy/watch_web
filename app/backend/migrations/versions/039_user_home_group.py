"""users.home_group_id: the home node of a user may be a scope group (a corps, a brigade or a plain group).

users.home_group_id INT NULL, foreign key fk_users_home_group_id -> scope_groups.id, index ix_users_home_group_id.
At most one of post_id / home_group_id is set: the API enforces it, there is no CHECK (authorization v3: no new CHECK
constraints). Existing users keep their home post or none; nothing is backfilled. The code reads the home through
auth/scope.home_node only.

CONTRACT = True, min_code_head = this revision. The column alone would be an expand change (nullable, the previous
release ignores it). What older code cannot read is a stored value: the events about a user homed at a group are
written to outbox_events with the scope key cg:<id> ("covers group": the holders at the group and above it, never
below; services/events/rights.py), and the hub of a release before this one refuses a scope key it does not know
(owner decision 2026-12-09). The previous release would also treat group-homed users as users without a home and
write their audit rows at the root. So a rollback by tag below this revision's code is refused by the schema check
(RELEASE.md "Roll back"): restore the pre-upgrade backup, or downgrade the schema first.

Guarded with inspector checks (CLAUDE.md "Migration rule after 002_sync_schema"): a fresh install whose users table
comes from the models has the column, its foreign key and its index already.

Downgrade: deletes the outbox_events rows with a cg: scope key (delivery data, hints only: older code cannot read
them), drops the foreign key, the index and the column (users homed at a group become users without a home: covered
at the root only, narrower access, never wider) and removes the contract (there was none before this revision).

Revision ID: 039_user_home_group
Revises: 038_idempotency_keys
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

from app.backend.migrations.support.compat import set_min_code_head

revision = "039_user_home_group"
down_revision = "038_idempotency_keys"
branch_labels = None
depends_on = None

CONTRACT = True

USERS = "users"
GROUPS = "scope_groups"
COLUMN = "home_group_id"
INDEX = "ix_users_home_group_id"
FK_NAME = "fk_users_home_group_id"
OUTBOX = "outbox_events"
COVERS_PREFIX = "cg:"       # frozen here: services/events/rights.py COVERS_PREFIX at this revision


def _log(message: str) -> None:
    print(f"[039_user_home_group] {message}")


def _columns() -> set:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(USERS)}


def _foreign_keys() -> list:
    """The names of the foreign keys on users.home_group_id (a fresh install from the models has an unnamed one)"""
    return [fk.get("name") for fk in sa.inspect(op.get_bind()).get_foreign_keys(USERS)
            if COLUMN in fk["constrained_columns"]]


def _indexes() -> set:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(USERS)}


def upgrade() -> None:
    if COLUMN not in _columns():
        _log(f"adding column {USERS}.{COLUMN}")
        with op.batch_alter_table(USERS) as batch:
            batch.add_column(sa.Column(COLUMN, sa.Integer(), nullable=True))
    # The index before the foreign key: MySQL / MariaDB give a foreign key without an index on its column an
    # implicit one named after the constraint, and the model's index would then be a second one
    if INDEX not in _indexes():
        _log(f"creating index {INDEX}")
        op.create_index(INDEX, USERS, [COLUMN])
    if not _foreign_keys():
        _log(f"creating foreign key {FK_NAME}")
        with op.batch_alter_table(USERS) as batch:
            batch.create_foreign_key(FK_NAME, GROUPS, [COLUMN], ["id"])
    # A contract by a stored value: code before this revision cannot read the scope key cg:<id> of outbox_events
    set_min_code_head(op, "039_user_home_group")


def downgrade() -> None:
    """Order matters on MySQL: the foreign key needs the index of its column, so the constraint goes first, then the
    index, then the column."""
    bind = op.get_bind()
    if OUTBOX in sa.inspect(bind).get_table_names():
        outbox = sa.table(OUTBOX, sa.column("scope_key", sa.String))
        removed = bind.execute(sa.delete(outbox).where(outbox.c.scope_key.like(COVERS_PREFIX + "%"))).rowcount
        if removed:
            _log(f"deleted {removed} event(s) with a {COVERS_PREFIX}<id> scope key (older code cannot read them)")
    if COLUMN in _columns():
        users = sa.table(USERS, sa.column(COLUMN, sa.Integer))
        homed = bind.execute(sa.select(sa.func.count()).select_from(users).where(users.c[COLUMN].is_not(None))).scalar()
        _log(f"dropping {USERS}.{COLUMN} ({homed} user(s) homed at a group become users without a home)")
        named = [name for name in _foreign_keys() if name]
        if named:
            with op.batch_alter_table(USERS) as batch:
                for name in named:
                    batch.drop_constraint(name, type_="foreignkey")
        if INDEX in _indexes():
            op.drop_index(INDEX, table_name=USERS)
        with op.batch_alter_table(USERS) as batch:
            batch.drop_column(COLUMN)
    set_min_code_head(op, None)
