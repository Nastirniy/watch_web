"""Datetimes are aware UTC at the database boundary (sqlmodel 0.0.45+: a datetime field of a table model is
`UTCDateTime`, a naive bind raises StatementError and a naive value compared with a value read from a model column
raises TypeError, or is silently unequal with ==). Two checks.

Columns: every datetime column of every table is `UTCDateTime`, except the columns pinned in NAIVE_COLUMNS, which keep
an explicit `DateTime(timezone=False)` on purpose (the database clock writes them, Python never binds them).

Producers: an AST walk (never a text scan) over app/backend (Alembic revisions excepted), tests/docker and tools finds
the calls that make a naive datetime: `.replace(tzinfo=None)`, `datetime.utcnow` (called or passed as a default
factory), `datetime.now()` and `now(tz=None)`, `fromtimestamp` without a zone, `strptime` of a format without `%z`,
`datetime(...)` and `datetime.combine` without a zone, `datetime.fromisoformat` (the text may carry no offset). A call
whose result is given a zone at once (`....replace(tzinfo=timezone.utc)`) is aware. The producers that stay are pinned
in NAIVE_ALLOWED by (file, count), never a whole file: a second one in an allowed file fails the test. The rest of the
risk (a naive value built in a way this walk does not name) rests on review and the backup tests."""
import ast
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator
from sqlmodel import SQLModel

import app.backend.models
from tests.paths import BACKEND_DIR, PROJECT_ROOT, TESTS_DIR

# (table, column): an explicit naive column. outbox_events.occurred_at and scope_tree_changes.created_at are
# DATETIME(6) written by the database clock (UTC_TIMESTAMP(6)) and compared in SQL only.
NAIVE_COLUMNS: Set[Tuple[str, str]] = {("outbox_events", "occurred_at"), ("scope_tree_changes", "created_at")}

# file (from the project root) -> number of naive producers it keeps, with the reason
NAIVE_ALLOWED: Dict[str, int] = {
    # _naive_utc (the cutoff of reflected tables, a backup may be an older schema) and the cutoff read from the text
    # of a purge row, which is made aware or naive by the same function before the reflected tables see it
    "app/backend/services/backups/carry_over.py": 2,
    # the audit_logs row a restore writes into a reflected table
    "app/backend/services/backups/restore.py": 1,
    # schema_compat.updated_at through a core table with a plain DateTime
    "app/backend/migrations/support/compat.py": 1,
    # the keyring state: a text without an offset is refused one line below (a naive value is never returned)
    "app/backend/auth/token_keys.py": 1,
    # the manifest: a text without an offset is refused one line below
    "app/backend/services/backups/manifest.py": 1,
    # last-run.json is written by services/backups/dump.py with an aware isoformat()
    "app/backend/services/backups/catalog.py": 2,
    # the signer answers the not_after of its CA certificate as an aware isoformat()
    "app/backend/services/signer_client.py": 1,
}

SCANNED_DIRS = (BACKEND_DIR, TESTS_DIR / "docker", PROJECT_ROOT / "tools")
EXCLUDED_DIR = BACKEND_DIR / "migrations" / "versions"
DATETIME_NAME = "datetime"
MODELS_PACKAGE = app.backend.models.__name__  # imported for its tables: SQLModel.metadata is empty without it


def _is_datetime_type(column_type: object) -> bool:
    if isinstance(column_type, DateTime):
        return True
    return isinstance(column_type, TypeDecorator) and isinstance(column_type.impl, DateTime)


def test_every_model_datetime_column_is_utc() -> None:
    from sqlmodel.sql.sqltypes import UTCDateTime
    found: List[str] = []
    assert MODELS_PACKAGE
    for table in SQLModel.metadata.tables.values():
        for column in table.columns:
            if not _is_datetime_type(column.type):
                continue
            pinned = (table.name, column.name) in NAIVE_COLUMNS
            if isinstance(column.type, UTCDateTime) == pinned:
                found.append(f"{table.name}.{column.name} is {type(column.type).__name__}"
                             + (" (pinned as naive: remove it from NAIVE_COLUMNS)" if pinned else ""))
    assert not found, "datetime columns that are not UTCDateTime (or pinned in NAIVE_COLUMNS): " + ", ".join(found)


def _is_datetime(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == DATETIME_NAME


def _keyword(call: ast.Call, name: str) -> Optional[ast.keyword]:
    return next((kw for kw in call.keywords if kw.arg == name), None)


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _zone_given(call: ast.Call, position: int, name: str) -> bool:
    """A zone is passed (by name, or at the position) and it is not None"""
    keyword = _keyword(call, name)
    if keyword is not None:
        return not _is_none(keyword.value)
    return len(call.args) > position and not _is_none(call.args[position])


def _given_a_zone_at_once(tree: ast.AST) -> Set[int]:
    """The nodes `X` of `X.replace(tzinfo=<not None>)`: whatever X made, it is aware afterwards"""
    nodes: Set[int] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "replace"):
            keyword = _keyword(node, "tzinfo")
            if keyword is not None and not _is_none(keyword.value):
                nodes.add(id(node.func.value))
    return nodes


def naive_producers(tree: ast.AST) -> List[Tuple[int, str]]:
    """(line, what) of every naive producer in a module"""
    aware_at_once = _given_a_zone_at_once(tree)
    found: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Attribute) and node.attr == "utcnow" and _is_datetime(node.value):
            found.append((line, "datetime.utcnow"))
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "replace":
            keyword = _keyword(node, "tzinfo")
            if keyword is not None and _is_none(keyword.value):
                found.append((line, ".replace(tzinfo=None)"))
        elif isinstance(func, ast.Attribute) and _is_datetime(func.value):
            if func.attr == "now" and not _zone_given(node, 0, "tz"):
                found.append((line, "datetime.now() without a zone"))
            elif func.attr == "fromtimestamp" and not _zone_given(node, 1, "tz"):
                found.append((line, "datetime.fromtimestamp() without a zone"))
            elif func.attr == "fromisoformat":
                found.append((line, "datetime.fromisoformat (the text may carry no offset)"))
            elif func.attr == "strptime" and id(node) not in aware_at_once:
                fmt = node.args[1] if len(node.args) > 1 else None
                if not (isinstance(fmt, ast.Constant) and isinstance(fmt.value, str) and "%z" in fmt.value):
                    found.append((line, "datetime.strptime without %z"))
            elif func.attr == "combine" and id(node) not in aware_at_once and not _zone_given(node, 2, "tzinfo"):
                found.append((line, "datetime.combine without a zone"))
        elif _is_datetime(func) and not _zone_given(node, 7, "tzinfo"):
            found.append((line, "datetime(...) without tzinfo"))
    return sorted(found)


def _sources() -> Iterator[Path]:
    for directory in SCANNED_DIRS:
        if not directory.exists():
            continue
        for path in sorted(directory.rglob("*.py")):
            if EXCLUDED_DIR in path.parents:
                continue
            yield path


def test_no_naive_datetime_in_the_backend() -> None:
    per_file: Dict[str, List[Tuple[int, str]]] = {}
    for path in _sources():
        found = naive_producers(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if found:
            per_file[path.relative_to(PROJECT_ROOT).as_posix()] = found
    problems: List[str] = []
    for name, found in per_file.items():
        allowed = NAIVE_ALLOWED.get(name, 0)
        if len(found) != allowed:
            problems.append(f"{name}: {len(found)} naive producers, {allowed} allowed: "
                            + "; ".join(f"line {line} {what}" for line, what in found))
    problems.extend(f"{name}: allowed {count}, none found (remove the entry)"
                    for name, count in NAIVE_ALLOWED.items() if name not in per_file)
    assert not problems, "\n".join(problems)


def test_the_walk_names_what_it_promises() -> None:
    sample = ast.parse("\n".join([
        "a = x.replace(tzinfo=None)",
        "b = datetime.utcnow()",
        "c = field(default_factory=datetime.utcnow)",
        "d = datetime.now()",
        "e = datetime.now(tz=None)",
        "f = datetime.fromtimestamp(1)",
        "g = datetime.strptime(s, '%Y')",
        "h = datetime(2020, 1, 1)",
        "i = datetime.combine(d, t)",
        "j = datetime.fromisoformat(s)",
    ]))
    assert [line for line, _ in naive_producers(sample)] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    aware = ast.parse("\n".join([
        "a = datetime.now(timezone.utc)",
        "b = datetime.fromtimestamp(1, tz=timezone.utc)",
        "c = datetime.strptime(s, '%Y').replace(tzinfo=timezone.utc)",
        "d = datetime.strptime(s, '%Y%z')",
        "e = datetime(2020, 1, 1, tzinfo=timezone.utc)",
        "f = datetime.combine(d, t).replace(tzinfo=timezone.utc)",
        "g = datetime.combine(d, t, tzinfo=timezone.utc)",
        "h = date.fromisoformat(s)",
    ]))
    assert naive_producers(aware) == []
