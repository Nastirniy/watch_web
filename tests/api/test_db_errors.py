"""Known constraints are recognised by the driver's error, never by the SQL text or its parameters."""
import sqlite3

from sqlalchemy.exc import DataError, IntegrityError

from app.backend.utils.db_errors import is_data_too_long, is_unique_violation, is_unique_violation_of


class MySQLError(Exception):
    """Shape of pymysql.err.* (what aiomysql raises): args = (errno, message)"""


def wrap(error_class, orig, params=("x",)):
    return error_class("INSERT INTO posts (code) VALUES (%s)", params, orig)


def test_unique_violation_by_driver_error():
    assert is_unique_violation(wrap(IntegrityError, MySQLError(1062, "Duplicate entry 'A' for key 'posts.ix_posts_code'")))
    assert is_unique_violation(wrap(IntegrityError, MySQLError(1062, "localized message, no english text")))
    assert is_unique_violation(wrap(IntegrityError, sqlite3.IntegrityError("UNIQUE constraint failed: posts.code")))


def test_other_constraints_are_not_unique_violations():
    assert not is_unique_violation(wrap(IntegrityError, MySQLError(1452, "Cannot add or update a child row: a foreign key constraint fails")))
    assert not is_unique_violation(wrap(IntegrityError, sqlite3.IntegrityError("FOREIGN KEY constraint failed")))
    # the parameters are part of str(exc), never of the decision
    assert not is_unique_violation(wrap(IntegrityError, MySQLError(1048, "Column 'name' cannot be null"), params=("Duplicate entry",)))


def test_unique_violation_of_one_index():
    index = "uq_idempotency_keys_user_operation_key"
    assert is_unique_violation_of(wrap(IntegrityError, MySQLError(1062, f"Duplicate entry '1-c-k' for key '{index}'")),
                                  "idempotency_keys", index), "MariaDB 11.8 (measured)"
    assert is_unique_violation_of(wrap(IntegrityError, MySQLError(
        1062, f"Duplicate entry '1-c-k' for key 'idempotency_keys.{index}'")), "idempotency_keys", index), "MySQL 8"
    assert not is_unique_violation_of(wrap(IntegrityError, MySQLError(1062, "Duplicate entry '1' for key 'PRIMARY'")),
                                      "idempotency_keys", index)
    assert not is_unique_violation_of(wrap(IntegrityError, MySQLError(1452, f"a foreign key constraint fails '{index}'")),
                                      "idempotency_keys", index)
    assert is_unique_violation_of(wrap(IntegrityError, sqlite3.IntegrityError(
        "UNIQUE constraint failed: idempotency_keys.user_id, idempotency_keys.operation, idempotency_keys.key_hash")),
        "idempotency_keys", index)
    assert not is_unique_violation_of(wrap(IntegrityError, sqlite3.IntegrityError("UNIQUE constraint failed: posts.code")),
                                      "idempotency_keys", index)


def test_data_too_long():
    assert is_data_too_long(wrap(DataError, MySQLError(1406, "Data too long for column 'username' at row 1")))
    assert not is_data_too_long(wrap(DataError, MySQLError(1366, "Incorrect integer value")))
    assert not is_data_too_long(wrap(IntegrityError, sqlite3.IntegrityError("UNIQUE constraint failed: users.username")))
