"""Datetimes are aware UTC at the database boundary (sqlmodel 0.0.45+: a datetime field of a table model is
`UTCDateTime`, a naive bind raises StatementError and a naive value compared with a value read from a model column
raises TypeError, or is silently unequal with ==). Two checks.

Columns: every datetime column of every table is `UTCDateTime`, except the columns pinned in NAIVE_COLUMNS, which keep
an explicit `DateTime(timezone=False)` on purpose (the database clock writes them, Python never binds them).

Producers: an AST walk (never a text scan) over app/backend (Alembic revisions excepted), tests/docker and tools finds
what makes a naive datetime, through the names the module binds to the datetime class (`datetime`, `datetime.datetime`,
`from datetime import datetime as DT`): `.replace(tzinfo=None)`; `utcnow`, `today`, `utcfromtimestamp`,
`fromisoformat` (the text may carry no offset), `datetime.min` and `datetime.max`; `now` and `fromtimestamp` without a
zone; `strptime` of a format without `%z`; `combine` and `datetime(...)` without a zone; and any of these class
attributes passed uncalled (`default_factory=datetime.now`). A producer whose result is given a zone at once
(`....replace(tzinfo=timezone.utc)`) is aware, and `datetime.min.time()` makes a time, not a datetime. The producers
that stay are pinned in NAIVE_ALLOWED by (file, count), never a whole file: a second one in an allowed file fails the
test. The rest of the risk (a naive value built in a way this walk does not name) rests on review and the backup tests."""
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
    # of a purge row, which the same function always returns naive (aware texts go through _naive_utc)
    "app/backend/services/backups/carry_over.py": 2,
    # the audit_logs row a restore writes into a reflected table
    "app/backend/services/backups/restore.py": 1,
    # schema_compat.updated_at through a core table with a plain DateTime
    "app/backend/migrations/support/compat.py": 1,
    # the keyring state: a text without an offset is refused one line below (a naive value is never returned)
    "app/backend/auth/tokens/keys.py": 1,
    # the manifest: a text without an offset is refused one line below
    "app/backend/services/backups/manifest.py": 1,
    # last-run.json is written by services/backups/dump.py with an aware isoformat()
    "app/backend/services/backups/catalog.py": 2,
    # the signer answers the not_after of its CA certificate as an aware isoformat()
    "app/backend/services/certificates/signer_client.py": 1,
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


def _datetime_names(tree: ast.AST) -> Tuple[Set[str], Set[str]]:
    """(names of the datetime class, names of the datetime module) a module binds, beside the plain `datetime`"""
    classes, modules = {DATETIME_NAME}, {DATETIME_NAME}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            classes.update(alias.asname or alias.name for alias in node.names if alias.name == DATETIME_NAME)
        elif isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "datetime")
    return classes, modules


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


# class attributes that make a naive datetime whatever they are given, called or not
ALWAYS_NAIVE = {"utcnow", "today", "utcfromtimestamp", "fromisoformat", "min", "max"}
ZONE_CHECKED = {"now", "fromtimestamp", "strptime", "combine"}


def _zone_missing(attr: str, call: ast.Call) -> bool:
    if attr == "now":
        return not _zone_given(call, 0, "tz")
    if attr == "fromtimestamp":
        return not _zone_given(call, 1, "tz")
    if attr == "combine":
        return not _zone_given(call, 2, "tzinfo")
    fmt = call.args[1] if len(call.args) > 1 else None
    return not (isinstance(fmt, ast.Constant) and isinstance(fmt.value, str) and "%z" in fmt.value)


def naive_producers(tree: ast.AST) -> List[Tuple[int, str]]:
    """(line, what) of every naive producer in a module"""
    classes, modules = _datetime_names(tree)

    def is_class(node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in classes
        return (isinstance(node, ast.Attribute) and node.attr == DATETIME_NAME
                and isinstance(node.value, ast.Name) and node.value.id in modules)

    aware_at_once = _given_a_zone_at_once(tree)
    calls = {id(node.func): node for node in ast.walk(tree) if isinstance(node, ast.Call)}
    times = {id(node.value) for node in ast.walk(tree)
             if isinstance(node, ast.Attribute) and node.attr == "time" and isinstance(node.value, ast.Attribute)}
    found: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "replace":
                keyword = _keyword(node, "tzinfo")
                if keyword is not None and _is_none(keyword.value):
                    found.append((line, ".replace(tzinfo=None)"))
            elif is_class(func) and id(node) not in aware_at_once and not _zone_given(node, 7, "tzinfo"):
                found.append((line, "datetime(...) without tzinfo"))
        elif isinstance(node, ast.Attribute) and is_class(node.value):
            call = calls.get(id(node))
            if id(node) in aware_at_once or (call is not None and id(call) in aware_at_once):
                continue
            if node.attr in ("min", "max") and id(node) in times:
                continue
            if node.attr in ALWAYS_NAIVE:
                found.append((line, f"datetime.{node.attr}"))
            elif node.attr in ZONE_CHECKED and (call is None or _zone_missing(node.attr, call)):
                found.append((line, f"datetime.{node.attr}" + (" passed uncalled" if call is None else " without a zone")))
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
    naive = [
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
        "k = field(default_factory=datetime.now)",
        "l = datetime.today()",
        "m = datetime.utcfromtimestamp(1)",
        "n = datetime.datetime.now()",
        "o = DT.now()",
        "p = DT(2020, 1, 1)",
        "q = datetime.min",
        "r = field(default_factory=datetime.fromtimestamp)",
        "s = M.datetime.utcnow()",
        "t = datetime.max.replace(tzinfo=None)",
    ]
    imports = ["import datetime as M", "from datetime import datetime as DT"]
    found = naive_producers(ast.parse("\n".join(imports + naive)))
    assert [line - len(imports) for line, _ in found] == list(range(1, len(naive) + 1)) + [20], found
    aware = ast.parse("\n".join([
        "a = datetime.now(timezone.utc)",
        "b = datetime.fromtimestamp(1, tz=timezone.utc)",
        "c = datetime.strptime(s, '%Y').replace(tzinfo=timezone.utc)",
        "d = datetime.strptime(s, '%Y%z')",
        "e = datetime(2020, 1, 1, tzinfo=timezone.utc)",
        "f = datetime.combine(d, t).replace(tzinfo=timezone.utc)",
        "g = datetime.combine(d, t, tzinfo=timezone.utc)",
        "h = date.fromisoformat(s)",
        "i = datetime.now().replace(tzinfo=timezone.utc)",
        "j = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)",
        "k = datetime.min.replace(tzinfo=timezone.utc)",
        "l = datetime.combine(d, datetime.min.time()).replace(tzinfo=timezone.utc)",
        "m = datetime(2020, 1, 1).replace(tzinfo=timezone.utc)",
    ]))
    assert naive_producers(aware) == []
