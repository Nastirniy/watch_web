"""Every comparison of a model attribute in app/backend and tests/ goes through col() (CLAUDE.md, Lint):
`Model.attr == value` is a bool to the type checker, which where() takes, so the type of the SQL expression would be a
lie; col() returns the same column (same SQL, tests/infra/test_columns.py) typed as one. The models are the real table
classes, so a comparison on an instance (`user.id == user_id`) never matches; an alias made with aliased(Model) counts
as the model. The samples of the guard's own tests below are strings, not code: they keep their plain comparisons."""
import ast
import importlib
import importlib.util
from pathlib import Path
from typing import Dict, List, Set

import pytest
from sqlalchemy.orm import QueryableAttribute
from sqlmodel import SQLModel

import app.backend.models
from tests.paths import BACKEND_DIR, PROJECT_ROOT, TESTS_DIR

# Alembic revisions are frozen history: never edited (CLAUDE.md, Database Migrations)
EXCLUDED_DIR = BACKEND_DIR / "migrations" / "versions"
# The operators SQLAlchemy turns into SQL; `in` / `is` on a column are Python and no SQL anyway
SQL_OPERATORS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
MODELS_PACKAGE = app.backend.models.__name__


def _table_models() -> Set[type]:
    found: Set[type] = set()
    pending = list(SQLModel.__subclasses__())
    while pending:
        cls = pending.pop()
        pending.extend(cls.__subclasses__())
        if "__table__" in cls.__dict__:
            found.add(cls)
    return found


TABLE_MODELS = _table_models()


def _module_of(path: Path) -> str:
    parts = list(path.relative_to(PROJECT_ROOT).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imported_module(node: ast.ImportFrom, package: str) -> str:
    if node.level == 0:
        return node.module or ""
    return importlib.util.resolve_name("." * node.level + (node.module or ""), package)


def _model_names(tree: ast.AST, module: str, package: str) -> Dict[str, type]:
    """The names a module binds to a table model: imports from the models package (any depth, aliases kept), classes it
    defines itself and `alias = aliased(Model)`"""
    names: Dict[str, type] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = _imported_module(node, package)
            if source != MODELS_PACKAGE and not source.startswith(MODELS_PACKAGE + "."):
                continue
            imported = importlib.import_module(source)
            for alias in node.names:
                value = getattr(imported, alias.name, None)
                if isinstance(value, type) and value in TABLE_MODELS:
                    names[alias.asname or alias.name] = value
        elif isinstance(node, ast.ClassDef):
            for cls in TABLE_MODELS:
                if cls.__module__ == module and cls.__name__ == node.name:
                    names[node.name] = cls
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "aliased" and node.value.args
                and isinstance(node.value.args[0], ast.Name) and node.value.args[0].id in names):
            names[node.targets[0].id] = names[node.value.args[0].id]
    return names


def _is_model_attribute(node: ast.expr, names: Dict[str, type]) -> bool:
    if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
        return False
    model = names.get(node.value.id)
    return model is not None and isinstance(getattr(model, node.attr, None), QueryableAttribute)


def plain_comparisons(source: str, module: str, is_package: bool = False) -> List[str]:
    """`line: Model.attr` for every side of a SQL comparison that is a model attribute not wrapped in col()"""
    tree = ast.parse(source)
    names = _model_names(tree, module, module if is_package else module.rpartition(".")[0])
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(isinstance(op, SQL_OPERATORS) for op in node.ops):
            found.extend(f"{side.lineno}: {ast.unparse(side)}" for side in [node.left, *node.comparators]
                         if _is_model_attribute(side, names))
    return found


def test_model_attributes_are_compared_through_col():
    offenders = []
    for path in sorted([*BACKEND_DIR.rglob("*.py"), *TESTS_DIR.rglob("*.py")]):
        if EXCLUDED_DIR in path.parents:
            continue
        source = path.read_text(encoding="utf-8-sig")
        for found in plain_comparisons(source, _module_of(path), is_package=path.name == "__init__.py"):
            offenders.append(f"{path.relative_to(PROJECT_ROOT).as_posix()}:{found}")
    assert offenders == [], "wrap the model attribute in col() (sqlmodel):\n" + "\n".join(offenders)


SAMPLE_MODULE = "app.backend.services.sample"


@pytest.mark.parametrize("source, expected", [
    ("from app.backend.models.user import User\nq = select(User).where(User.id == 3)", ["2: User.id"]),
    ("from app.backend.models.user import User\nq = select(User).where(3 != User.id)", ["2: User.id"]),
    ("from app.backend.models.user import User as U\nq = and_(U.id > 1, U.id <= 9)", ["2: U.id", "2: U.id"]),
    ("from app.backend.models import Post, User\nq = join(Post, User, Post.id == User.id)",
     ["2: Post.id", "2: User.id"]),
    ("from app.backend.models.role import Role\nr = aliased(Role)\nq = r.builtin_key == 'x'", ["3: r.builtin_key"]),
    ("from app.backend.models.post import Post\nq = Post.online_user_count > 0", ["2: Post.online_user_count"]),
    ("from app.backend.models.user import User\nq = select(User).where(col(User.id) == 3)", []),
    ("from app.backend.models.user import User\nok = user.id == 3 and User.__name__ == 'User'", []),
    ("from app.backend.models.user import User\nok = User.id in ids or User.id is None", []),
    ("User = object\nq = User.id == 3", []),
], ids=["eq", "reversed", "alias", "both-sides", "aliased", "column-property", "col", "instance", "in-is",
        "not-a-model"])
def test_the_guard_finds_plain_comparisons(source, expected):
    assert plain_comparisons(source, SAMPLE_MODULE) == expected


def test_the_guard_resolves_relative_imports_of_the_models():
    source = "from .user import User\nq = User.id == 3"
    assert plain_comparisons(source, "app.backend.models.sample") == ["2: User.id"]
    assert plain_comparisons(source, "app.backend.models", is_package=True) == ["2: User.id"]
