"""A core statement that changes the scope tree records the change (models/scope_tree_change.py, auth/tree_cache.py).

The ORM flush records every change of the tree by itself (the before_flush hook). A core statement bypasses the flush:
update(Post) / update(ScopeGroup) that sets a column of the tree (posts.group_id, posts.is_deleted,
scope_groups.parent_id, scope_groups.is_deleted, scope_groups.kind), any delete or insert of those tables, and SQL
text that writes them. Each one in app/backend (migrations/versions excepted: frozen history, run while no api
serves the new schema) must sit in a function that calls note_scope_tree_change, or every api process would keep its
old tree until the cache's TTL.
"""
import ast
import re
from pathlib import Path
from typing import Iterator, List, Optional, Set, Tuple

from app.backend.models.scope_tree_change import TREE_COLUMNS
from app.backend.utils.columns import table_of
from tests.paths import BACKEND_DIR, PROJECT_ROOT

EXCLUDED_DIR = BACKEND_DIR / "migrations" / "versions"
TREE_MODELS = {model.__name__ for model in TREE_COLUMNS}
TREE_TABLES = {table_of(model).name for model in TREE_COLUMNS}
COLUMNS = {name for names in TREE_COLUMNS.values() for name in names}
STATEMENTS = {"update", "delete", "insert"}
HELPER = "note_scope_tree_change"
SQL_TEXT = re.compile(r"\b(update|delete\s+from|insert\s+into|replace\s+into)\s+`?(%s)`?\b"
                      % "|".join(sorted(TREE_TABLES)), re.IGNORECASE)
TEXT_CALLS = {"text", "exec_driver_sql"}

SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _name(node: ast.expr) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _table_aliases(tree: ast.Module) -> Set[str]:
    """Module names bound to table_of(Post) / table_of(ScopeGroup) (or their .c)"""
    aliases: Set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and _names_tree_table(node.value, aliases):
            aliases.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return aliases


def _names_tree_table(node: ast.expr, aliases: Set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in TREE_MODELS or node.id in aliases
    if isinstance(node, ast.Call) and _name(node.func) == "table_of" and node.args:
        return _names_tree_table(node.args[0], aliases)
    return False


def _statement_calls(scope: ast.AST, aliases: Set[str]) -> Iterator[Tuple[ast.Call, str]]:
    for node in ast.walk(scope):
        if isinstance(node, ast.Call) and _name(node.func) in STATEMENTS and node.args \
                and _names_tree_table(node.args[0], aliases):
            yield node, str(_name(node.func))


def _touches_tree(statement: ast.AST, kind: str) -> bool:
    """delete and insert always; an update when its values() name a tree column or are not keywords"""
    if kind != "update":
        return True
    values = [node for node in ast.walk(statement)
              if isinstance(node, ast.Call) and _name(node.func) == "values"]
    if not values:
        return True
    for call in values:
        if call.args or any(keyword.arg is None for keyword in call.keywords):
            return True
        if any(keyword.arg in COLUMNS for keyword in call.keywords):
            return True
    return False


def _statement_of(scope: ast.AST, inner: ast.AST) -> ast.AST:
    """The innermost statement of the function that holds inner (its whole chain: .where(...).values(...)); the
    statements holding it lie on one path and ast.walk goes breadth first, so the last one found"""
    found = inner
    for statement in ast.walk(scope):
        if isinstance(statement, ast.stmt) and statement is not scope \
                and any(node is inner for node in ast.walk(statement)):
            found = statement
    return found


def _calls_helper(scope: ast.AST) -> bool:
    return any(isinstance(node, ast.Call) and _name(node.func) == HELPER for node in ast.walk(scope))


def _sql_texts(scope: ast.AST) -> Iterator[ast.Call]:
    for node in ast.walk(scope):
        if isinstance(node, ast.Call) and _name(node.func) in TEXT_CALLS and node.args \
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) \
                and SQL_TEXT.search(node.args[0].value):
            yield node


def findings_of(source: str, label: str) -> List[str]:
    tree = ast.parse(source)
    aliases = _table_aliases(tree)
    found: List[str] = []
    scopes = [node for node in ast.walk(tree) if isinstance(node, SCOPES)]
    for scope in scopes:
        if _calls_helper(scope):
            continue
        inner = {id(node) for other in scopes if other is not scope and any(n is other for n in ast.walk(scope))
                 for node in ast.walk(other)}
        for call, kind in _statement_calls(scope, aliases):
            if id(call) not in inner and _touches_tree(_statement_of(scope, call), kind):
                found.append(f"{label}:{call.lineno} {scope.name}: {kind} of the scope tree without {HELPER}")
        for call in _sql_texts(scope):
            if id(call) not in inner:
                found.append(f"{label}:{call.lineno} {scope.name}: SQL text writes the scope tree without {HELPER}")
    module_level = [node for node in tree.body if not isinstance(node, (*SCOPES, ast.ClassDef))]
    for statement in module_level:
        for call, kind in _statement_calls(statement, aliases):
            if _touches_tree(statement, kind):
                found.append(f"{label}:{call.lineno} <module>: {kind} of the scope tree without {HELPER}")
    return found


def _backend_files() -> Iterator[Path]:
    for path in sorted(BACKEND_DIR.rglob("*.py")):
        if EXCLUDED_DIR not in path.parents:
            yield path


def test_core_writes_of_the_tree_record_the_change():
    found: List[str] = []
    for path in _backend_files():
        found.extend(findings_of(path.read_text(encoding="utf-8"), path.relative_to(PROJECT_ROOT).as_posix()))
    assert found == [], "\n".join(found)


def test_the_scan_sees_a_core_update_of_a_tree_column():
    source = (
        "async def move(session):\n"
        "    await session.exec(update(Post).where(col(Post.id) == 1).values(group_id=2))\n"
        "async def rename(session):\n"
        "    await session.exec(update(ScopeGroup).where(col(ScopeGroup.id) == 1).values(name='x'))\n"
        "async def archive(session):\n"
        "    await session.exec(update(table_of(ScopeGroup)).values(**{'is_deleted': True}))\n"
        "GROUPS = table_of(ScopeGroup)\n"
        "async def drop(session):\n"
        "    await session.exec(delete(GROUPS).where(GROUPS.c.id == 1))\n"
        "async def raw(session):\n"
        "    await session.exec(text('UPDATE posts SET group_id = 3'))\n"
        "async def recorded(session):\n"
        "    await session.exec(update(Post).values(is_deleted=True))\n"
        "    note_scope_tree_change(session)\n"
    )
    found = findings_of(source, "sample.py")
    assert [line.split(" ")[1] for line in found] == ["move:", "archive:", "drop:", "raw:"], found
