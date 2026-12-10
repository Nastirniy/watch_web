"""Classify database errors by the driver's own error, never by the SQL text or its parameters (str(exc) has both)."""
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

# MySQL error numbers: language independent, unlike the message (lc_messages)
MYSQL_DUPLICATE_ENTRY = 1062
MYSQL_DATA_TOO_LONG = 1406
MARIADB_RECORD_CHANGED = 1020  # innodb_snapshot_isolation: a row changed after the read view
MYSQL_DEADLOCK = 1213


def _mysql_errno(exc: DBAPIError) -> int | None:
    args = getattr(exc.orig, "args", ())
    return args[0] if args and isinstance(args[0], int) else None


def is_unique_violation(exc: IntegrityError) -> bool:
    """A unique index refused the row: MySQL 1062, sqlite "UNIQUE constraint failed" """
    return _mysql_errno(exc) == MYSQL_DUPLICATE_ENTRY or "UNIQUE constraint failed" in str(exc.orig)


def is_unique_violation_of(exc: IntegrityError, table: str, index: str) -> bool:
    """A unique violation of one index. MySQL / MariaDB 1062 name it quoted in the driver's message, also a localized
    one ("... for key 'index'", MySQL 8 "'table.index'"); sqlite names the table's columns ("UNIQUE constraint failed:
    table.col"), so on sqlite this holds for any unique index of the table"""
    if _mysql_errno(exc) == MYSQL_DUPLICATE_ENTRY:
        args: tuple[object, ...] = getattr(exc.orig, "args", ())
        message = args[1] if len(args) > 1 and isinstance(args[1], str) else ""
        return f"'{index}'" in message or f".{index}'" in message
    return f"UNIQUE constraint failed: {table}." in str(exc.orig)


def is_data_too_long(exc: DBAPIError) -> bool:
    """A value is longer than its column: MySQL 1406 (sqlite does not check lengths)"""
    return _mysql_errno(exc) == MYSQL_DATA_TOO_LONG


def is_write_conflict(exc: BaseException) -> bool:
    """The database refused a write because another transaction changed a row (MariaDB 1020 snapshot isolation, 1213
    deadlock): the same write in a new transaction may succeed. Any other error, a lost connection included, is not."""
    return isinstance(exc, OperationalError) and _mysql_errno(exc) in (MARIADB_RECORD_CHANGED, MYSQL_DEADLOCK)


def is_deadlock(exc: BaseException) -> bool:
    """InnoDB chose this transaction as the victim of a deadlock (1213) and rolled the whole transaction back: an
    expected outcome of concurrent writes, nothing of the transaction is stored. Not 1020: a snapshot conflict is a
    write that did not lock first (utils/row_locks.lock_first), a defect to fix. The number decides, not the class
    (pymysql raises it as OperationalError, older drivers as InternalError)."""
    return isinstance(exc, DBAPIError) and _mysql_errno(exc) == MYSQL_DEADLOCK
