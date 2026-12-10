"""What a restore keeps from the data it replaces (spec section 4, "Carry-over").

A rollback of the database must not undo what is final: a revoked certificate stays revoked, a certificate issued
after the backup comes back revoked (so a ca_issued one still goes on the CRL), the CRL number never goes backwards,
the sessions of the backup do not come back to life, and a move that waited in the backup does not run: the uploads it
waited for are gone with the sessions and clients of that moment, and a move nobody is watching any more must not
happen behind a restore. The audit log keeps its purges and its settings: rows a purge removed after the backup was
taken are removed again (they were removed for good, and their archive says so), the audit.purge rows come along, and
the switches and retentions stay as they are now. Runs inside the restore's transaction, before the swap.

outgoing / incoming are schema names (None: the default schema of the connection). The tables are reflected from
each schema, not taken from the models: a backup may be at an older migration, and only the columns a table has are
read and written. The outgoing schema may hold no tables at all (a restore into an empty database after a lost
datadir) or lack some (a migration that broke off): a table it lacks has nothing to carry, and every step reads it
as that. SQLAlchemy Core, so the same statements run on MariaDB and, in the tests, on SQLite with an
attached database.
"""
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import sqlalchemy as sa

from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import MoveStatus, RevocationReason, SessionEndReason, SessionRevokeCause
from app.backend.models.user import User, UserSession
from app.backend.models.user_certificate import CertificateAuthorityState, UserCertificate

CERTIFICATES = UserCertificate.__tablename__
CA_STATE = CertificateAuthorityState.__tablename__
SESSIONS = UserSession.__tablename__
USERS = User.__tablename__
POSTS = "posts"
SCOPE_GROUPS = "scope_groups"
MOVES = "pending_moves"
OUTBOX = "outbox_events"
AUDIT_LOGS = "audit_logs"
AUDIT_SETTINGS = "audit_settings"
PURGE_EVENT = AuditEvent.AUDIT_PURGE.code


OUTGOING = "outgoing"    # the data being replaced: the live database
INCOMING = "incoming"    # the data coming in: the backup (the kept schema, for an undo)
_SIDE_NAMES = {OUTGOING: "the database being replaced", INCOMING: "the data being restored"}


class CarryOverUnsupported(Exception):
    """A final state cannot be carried over, nothing was changed. side says which schema lacks the table: INCOMING
    has no table to carry it into (a backup older than migration 024), OUTGOING holds certificates to carry but not
    the users they belong to (a damaged live database)"""

    def __init__(self, table: str, side: str = INCOMING):
        super().__init__(f"{_SIDE_NAMES[side]} has no {table} table")
        self.table = table
        self.side = side


@dataclass(frozen=True)
class CarryOverResult:
    revocations: int
    certificates_added: int
    users_added: tuple[tuple[int, str], ...]     # (id, username as inserted): placeholders, archived
    crl_number: int
    sessions_ended: int
    moves_cancelled: int = 0
    events_removed: int = 0
    purges_reapplied: int = 0


def reflect_table(conn: sa.Connection, name: str, schema: Optional[str]) -> Optional[sa.Table]:
    """The table as the schema has it (a backup may be at an older migration), None when it has none. Public: the
    restore tool reflects audit_logs with it to write its own row (restore.py)."""
    if not sa.inspect(conn).has_table(name, schema=schema):
        return None
    # resolve_fks off: only this table is read. The tables its foreign keys name are not needed here, and a schema
    # that lacks one of them (a live database missing some tables) must not fail the reflection of this one
    return sa.Table(name, sa.MetaData(), schema=schema, autoload_with=conn, resolve_fks=False)


def _table(conn: sa.Connection, name: str, schema: Optional[str], side: str) -> sa.Table:
    """reflect_table of a table the step cannot do without: CarryOverUnsupported, naming the side, if it is missing"""
    table = reflect_table(conn, name, schema)
    if table is None:
        raise CarryOverUnsupported(name, side)
    return table


def known_columns(table: sa.Table, values: dict) -> dict:
    """The values of the columns the table has (the others are left out: an older schema lacks them). Public, like
    reflect_table."""
    return {key: value for key, value in values.items() if key in table.c}


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


USERNAME_MAX = 255


def _name_key(name: str) -> str:
    """How MariaDB's unique index compares usernames (the column collation): case and trailing spaces ignored"""
    return name.casefold().rstrip()


def _free_name(name: str, user_id: int, taken: set) -> str:
    """name, or name~<id> (~<id>-2, ...) cut to the column width, the first one no other user holds"""
    if _name_key(name) not in taken:
        return name
    for n in range(1, 1000):
        suffix = f"~{user_id}" if n == 1 else f"~{user_id}-{n}"
        candidate = name[:USERNAME_MAX - len(suffix)] + suffix
        if _name_key(candidate) not in taken:
            return candidate
    raise ValueError(f"no free username for user {user_id}")


def _add_placeholders(conn: sa.Connection, outgoing: Optional[str], incoming: Optional[str],
                      user_ids: set[int]) -> tuple[tuple[int, str], ...]:
    """Insert the users of user_ids from the outgoing data as archived placeholders (spec 8.2): no roles, no home
    post and no home group the incoming data lacks (the foreign keys would refuse the insert), a username taken in
    the incoming data suffixed with ~<id>"""
    if not user_ids:
        return ()
    # Certificates of the outgoing data without its users: they cannot come back revoked (damaged live data)
    out_users, in_users = _table(conn, USERS, outgoing, OUTGOING), _table(conn, USERS, incoming, INCOMING)
    posts = reflect_table(conn, POSTS, incoming)
    post_ids = set() if posts is None else set(conn.execute(sa.select(posts.c.id)).scalars())
    groups = reflect_table(conn, SCOPE_GROUPS, incoming)
    group_ids = set() if groups is None else set(conn.execute(sa.select(groups.c.id)).scalars())
    taken = {_name_key(name) for name in conn.execute(sa.select(in_users.c.username)).scalars()}
    added = []
    for row in conn.execute(sa.select(out_users).where(out_users.c.id.in_(sorted(user_ids)))
                            .order_by(out_users.c.id)).mappings():
        values = known_columns(in_users, dict(row))
        values.update(known_columns(in_users, {"is_active": False, "is_deleted": True}))
        if values.get("post_id") is not None and values["post_id"] not in post_ids:
            values["post_id"] = None
        if values.get("home_group_id") is not None and values["home_group_id"] not in group_ids:
            values["home_group_id"] = None
        values["username"] = _free_name(values["username"], row["id"], taken)
        taken.add(_name_key(values["username"]))
        conn.execute(sa.insert(in_users).values(**values))
        added.append((row["id"], values["username"]))
    return tuple(added)


def _json_value(value: object) -> object:
    """A JSON column's value as an object: MariaDB reflects JSON as LONGTEXT, so the value arrives as its text"""
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _for_column(column: sa.Column[Any], value: object) -> object:
    """A dict or list as the column takes it: itself for a JSON column, its text for a LONGTEXT one (MariaDB)"""
    if isinstance(value, (dict, list)) and not isinstance(column.type, sa.JSON):
        return json.dumps(value)
    return value


def _purge_rows(conn: sa.Connection, table: sa.Table) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The audit.purge rows of the table, oldest first, each with its params (rows without usable params left out)"""
    found: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in conn.execute(sa.select(table).where(table.c.event == PURGE_EVENT).order_by(table.c.id)).mappings():
        params = _json_value(row["params"])
        if isinstance(params, dict) and params.get("archive_sha256"):
            found.append((dict(row), params))
    return found


def _purge_cutoff(params: Mapping[str, Any]) -> Optional[datetime]:
    """The cutoff of a purge row as created_at is stored (UTC, no zone); None for params this code cannot read"""
    try:
        cutoff = datetime.fromisoformat(str(params["cutoff"]))
        int(params["max_id"])
        str(params["category_name"])
    except (KeyError, TypeError, ValueError):
        return None
    return _naive_utc(cutoff) if cutoff.tzinfo is not None else cutoff


def _purge_max_id(params: Mapping[str, Any]) -> int:
    try:
        return int(params["max_id"])
    except (KeyError, TypeError, ValueError):
        return 0


def _reapply_audit_purges(conn: sa.Connection, outgoing: Optional[str], incoming: Optional[str]) -> int:
    """Purges made after the backup was taken (services/audit/retention.py), applied to the backup's rows: every
    audit.purge row of the outgoing data removes the rows it removed before (its category, older than its cutoff,
    ids up to its last id; never a purge row). Matched by the sha256 of its archive:
    - the incoming data lacks it: the row is inserted too, under its id or, when the backup holds another row there,
      a new one;
    - the incoming data has it with a smaller last id (the backup was taken while the purge ran: the row is moved on
      batch by batch): the batches removed since are removed again and the incoming row takes the outgoing params;
    - the incoming data has it with the same or a later last id: nothing to do.
    The number of purges applied. A backup from before the audit catalog (no event / category / params columns) is
    left as it is: no purge can be applied to rows without a category."""
    out_audit, in_audit = reflect_table(conn, AUDIT_LOGS, outgoing), reflect_table(conn, AUDIT_LOGS, incoming)
    needed = ("id", "event", "category", "params", "created_at")
    if out_audit is None or in_audit is None or any(
            name not in table.c for name in needed for table in (out_audit, in_audit)):
        return 0
    known = {params["archive_sha256"]: (row["id"], _purge_max_id(params)) for row, params in _purge_rows(conn, in_audit)}
    applied = 0
    for row, params in _purge_rows(conn, out_audit):
        cutoff = _purge_cutoff(params)
        if cutoff is None:
            continue
        sha256, max_id = params["archive_sha256"], int(params["max_id"])
        have = known.get(sha256)
        if have is not None and have[1] >= max_id:
            continue
        conn.execute(sa.delete(in_audit).where(
            in_audit.c.category == str(params["category_name"]), in_audit.c.created_at < cutoff,
            in_audit.c.id <= max_id,
            sa.or_(in_audit.c.event.is_(None), in_audit.c.event != PURGE_EVENT)))
        if have is not None:
            # the purge went on after the backup: its row says so again
            conn.execute(sa.update(in_audit).where(in_audit.c.id == have[0]).values(
                params=_for_column(in_audit.c.params, params)))
            known[sha256] = (have[0], max_id)
            applied += 1
            continue
        values = known_columns(in_audit, row)
        if conn.execute(sa.select(in_audit.c.id).where(in_audit.c.id == row["id"])).first() is not None:
            del values["id"]
        for name in ("params", "old_values", "new_values", "details"):
            if name in values:
                values[name] = _for_column(in_audit.c[name], _json_value(values[name]))
        inserted = conn.execute(sa.insert(in_audit).values(**values))
        known[sha256] = (values.get("id", inserted.inserted_primary_key[0]), max_id)
        applied += 1
    return applied


def _carry_audit_settings(conn: sa.Connection, outgoing: Optional[str], incoming: Optional[str]) -> None:
    """The switches and retentions of the audit log stay as they are now: the incoming rows are replaced by the
    outgoing ones (a category without a row is on and kept). Either side from before migration 040: nothing to do
    (the migration creates the table, seeding its default rows)"""
    out_settings = reflect_table(conn, AUDIT_SETTINGS, outgoing)
    in_settings = reflect_table(conn, AUDIT_SETTINGS, incoming)
    if out_settings is None or in_settings is None:
        return
    rows = [known_columns(in_settings, dict(row)) for row in conn.execute(
        sa.select(out_settings).order_by(out_settings.c.category)).mappings()]
    conn.execute(sa.delete(in_settings))
    if rows:
        conn.execute(sa.insert(in_settings), rows)


def carry_over(conn: sa.Connection, outgoing: Optional[str], incoming: Optional[str],
               now: datetime) -> CarryOverResult:
    stamp = _naive_utc(now)
    out_certs, in_certs = reflect_table(conn, CERTIFICATES, outgoing), reflect_table(conn, CERTIFICATES, incoming)
    outgoing_rows = [] if out_certs is None else [
        dict(row) for row in conn.execute(sa.select(out_certs).order_by(out_certs.c.id)).mappings()]
    if in_certs is None and any(row["revoked_at"] is not None or row.get("ca_issued") for row in outgoing_rows):
        raise CarryOverUnsupported(CERTIFICATES, INCOMING)
    revoke: list[dict[str, Any]] = []
    users_added: tuple[tuple[int, str], ...] = ()
    added = 0
    if in_certs is not None:
        in_users = _table(conn, USERS, incoming, INCOMING)
        incoming_by_fp = {row["fingerprint_hash"]: row for row in conn.execute(sa.select(in_certs)).mappings()}
        incoming_ids = {row["id"] for row in incoming_by_fp.values()}
        user_ids = set(conn.execute(sa.select(in_users.c.id)).scalars())
        revoke = [row for row in outgoing_rows if row["revoked_at"] is not None
                  and row["fingerprint_hash"] in incoming_by_fp
                  and incoming_by_fp[row["fingerprint_hash"]]["revoked_at"] is None]
        missing = [row for row in outgoing_rows if row["fingerprint_hash"] not in incoming_by_fp]
        # users created after the backup come back archived, so their certificates can be carried (revoked)
        users_added = _add_placeholders(conn, outgoing, incoming,
                                        {row["user_id"] for row in missing} - user_ids)
        user_ids |= {user_id for user_id, _ in users_added}

        for row in revoke:
            conn.execute(sa.update(in_certs).where(in_certs.c.fingerprint_hash == row["fingerprint_hash"]).values(
                **known_columns(in_certs, {"revoked_at": row["revoked_at"], "revoked_by": row.get("revoked_by"),
                                   "revocation_reason": row.get("revocation_reason")})))
        for row in missing:
            values = dict(row)
            if values["id"] in incoming_ids:
                del values["id"]
            if values["revoked_at"] is None:
                values.update(revoked_at=stamp, revoked_by=None,
                              revocation_reason=RevocationReason.CESSATION_OF_OPERATION.value)
            conn.execute(sa.insert(in_certs).values(**known_columns(in_certs, values)))
            added += 1

    # The CRL state of the newer number, with its dates: /health compares revocations with published_at
    out_ca, in_ca = reflect_table(conn, CA_STATE, outgoing), reflect_table(conn, CA_STATE, incoming)
    out_state = None if out_ca is None else conn.execute(
        sa.select(out_ca).order_by(out_ca.c.crl_number.desc())).mappings().first()
    in_number = None if in_ca is None else conn.execute(sa.select(sa.func.max(in_ca.c.crl_number))).scalar()
    out_number = out_state["crl_number"] if out_state else 0
    crl_number = max(out_number, in_number or 0)
    if in_ca is not None and out_state is not None and in_number is not None and out_number > in_number:
        conn.execute(sa.update(in_ca).values(**known_columns(in_ca, {
            key: out_state[key] for key in ("crl_number", "this_update", "next_update", "published_at",
                                            "revoked_count") if key in out_state})))

    # Sessions of the backup end; a schema from before migration 015 has is_active instead of ended_at
    sessions = reflect_table(conn, SESSIONS, incoming)
    ended = 0
    if sessions is not None and "ended_at" in sessions.c:
        ended = conn.execute(sa.update(sessions).where(sessions.c.ended_at.is_(None)).values(**known_columns(sessions, {
            "ended_at": stamp, "end_reason": SessionEndReason.REVOKED.value,
            "revoke_cause": SessionRevokeCause.DATABASE_RESTORED.value}))).rowcount
    elif sessions is not None and "is_active" in sessions.c:
        ended = conn.execute(sa.update(sessions).where(sessions.c.is_active.is_(True)).values(is_active=False)).rowcount

    # A backup from before migration 035 has no such table
    moves = reflect_table(conn, MOVES, incoming)
    moves_cancelled = 0 if moves is None else conn.execute(
        sa.update(moves).where(moves.c.status == MoveStatus.WAITING.value).values(
            status=MoveStatus.CANCELLED.value, finished_at=stamp)).rowcount

    # Delivery data of the backup: it describes a past the restored rows contradict and must not replay. DELETE, not
    # TRUNCATE: TRUNCATE resets the counter before raise_statements raises it past the replaced data, so ids (and the
    # positions of clients) never go backwards. A backup from before migration 037 has no such table
    events = reflect_table(conn, OUTBOX, incoming)
    events_removed = 0 if events is None else conn.execute(sa.delete(events)).rowcount

    purges_reapplied = _reapply_audit_purges(conn, outgoing, incoming)
    _carry_audit_settings(conn, outgoing, incoming)
    return CarryOverResult(revocations=len(revoke), certificates_added=added, users_added=users_added,
                           crl_number=crl_number, sessions_ended=ended, moves_cancelled=moves_cancelled,
                           events_removed=events_removed, purges_reapplied=purges_reapplied)


def user_state_differences(conn: sa.Connection, outgoing: Optional[str],
                           incoming: Optional[str]) -> list[tuple[int, str, str]]:
    """Users whose is_active / is_deleted differ (outgoing -> incoming): reported, never changed. A side without a
    users table (an empty live database) has no user to compare: no difference"""
    out_users, in_users = reflect_table(conn, USERS, outgoing), reflect_table(conn, USERS, incoming)
    if out_users is None or in_users is None:
        return []
    rows = conn.execute(
        sa.select(out_users.c.id, out_users.c.username, out_users.c.is_active, out_users.c.is_deleted,
                  in_users.c.is_active.label("in_active"), in_users.c.is_deleted.label("in_deleted"))
        .join(in_users, in_users.c.id == out_users.c.id).order_by(out_users.c.id)).mappings()
    differences = []
    for row in rows:
        if bool(row["is_active"]) != bool(row["in_active"]):
            differences.append((row["id"], row["username"], f"is_active {bool(row['is_active'])}->{bool(row['in_active'])}"))
        if bool(row["is_deleted"]) != bool(row["in_deleted"]):
            differences.append((row["id"], row["username"], f"is_deleted {bool(row['is_deleted'])}->{bool(row['in_deleted'])}"))
    return differences
