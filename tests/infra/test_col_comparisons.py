"""Every comparison of a model attribute in app/backend and tests/ goes through col() (CLAUDE.md, Lint):
`Model.attr == value` is a bool to the type checker, which where() takes, so the type of the SQL expression would be a
lie; col() returns the same column (same SQL, tests/infra/test_columns.py) typed as one.
Two rules. A known model: a name bound to a real table class (imported from the models package, defined in the module,
or an alias `x = aliased(Model)` in the function that makes it), anywhere in the code; a comparison on an instance
(`user.id == user_id`) never matches. A model in a variable or a parameter (`table = Post if ... else ScopeGroup`,
`def f(model)`): inside the arguments of where / filter / and_ / or_ / not_ / case / join / outerjoin / having, a side
`name.column` whose column is the name of a mapped column of some table model, in a comparison none of whose sides is
typed SQL already (col(...), func.x(...), a Core column `t.c.name` or `T.name` with `T = t.c`): an instance compared to
a col() side (`col(X.id) == user.id`) is fine, a bare `name.id == value` handed to where() is SQL or a bug.
The samples of the guard's own tests below are strings, not code: they keep their plain comparisons."""
import ast
import importlib
import importlib.util
from collections import Counter
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

import pytest
from sqlalchemy import inspect as sa_inspect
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
# Names of the mapped columns (column properties included) of every table model
MAPPED_COLUMNS = {key for model in TABLE_MODELS for key in sa_inspect(model).column_attrs.keys()}
# Calls whose arguments are SQL conditions, as a function (and_) or a method (.where)
SQL_CALLS = {"where", "filter", "and_", "or_", "not_", "case", "join", "outerjoin", "having"}
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
# (file, function) whose plain comparisons are the point: the SQL text col() must give again
DELIBERATE_PLAIN = {("tests/infra/test_columns.py", "test_not_archived_is_the_text_of_the_plain_comparison")}


class Finding(NamedTuple):
    line: int
    text: str
    function: str
    rule: str


def _module_of(path: Path) -> str:
    parts = list(path.relative_to(PROJECT_ROOT).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imported_module(node: ast.ImportFrom, package: str) -> str:
    if node.level == 0:
        return node.module or ""
    return importlib.util.resolve_name("." * node.level + (node.module or ""), package)


def _model_names(tree: ast.AST, module: str, package: str) -> Dict[str, type]:
    """The names a module binds to a table model anywhere in it: imports from the models package (any depth, aliases
    kept) and the classes it defines itself"""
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
    return names


def _own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes of a scope without those of the functions, lambdas and classes nested in it"""
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, SCOPES):
            pending.extend(ast.iter_child_nodes(node))


def _aliased_model(value: Optional[ast.expr], names: Dict[str, type]) -> Optional[type]:
    """The model of `aliased(Model, ...)`, `orm.aliased(Model)` or `sa.orm.aliased(Model)`"""
    if not (isinstance(value, ast.Call) and value.args and isinstance(value.args[0], ast.Name)):
        return None
    func = value.func
    if not ((isinstance(func, ast.Name) and func.id == "aliased")
            or (isinstance(func, ast.Attribute) and func.attr == "aliased")):
        return None
    return names.get(value.args[0].id)


def _aliases(scope: ast.AST, names: Dict[str, type]) -> Dict[str, type]:
    """`alias = aliased(Model)` in a scope: plain, annotated and tuple assignments (`a, b = aliased(R), aliased(R)`)"""
    found: Dict[str, type] = {}
    for node in _own_nodes(scope):
        pairs: List[Tuple[ast.expr, Optional[ast.expr]]] = []
        if isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, ast.AnnAssign):
            pairs = [(node.target, node.value)]
        for target, value in pairs:
            if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple) and len(target.elts) == len(value.elts):
                pairs.extend(zip(target.elts, value.elts, strict=True))
            elif isinstance(target, ast.Name):
                model = _aliased_model(value, {**names, **found})
                if model is not None:
                    found[target.id] = model
    return found


def _is_model_attribute(node: ast.expr, names: Dict[str, type]) -> bool:
    if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
        return False
    model = names.get(node.value.id)
    return model is not None and isinstance(getattr(model, node.attr, None), QueryableAttribute)


def _is_sql_call(node: ast.Call) -> bool:
    """where / filter / and_ / ... as a function or a method; str.join (`", ".join(...)`) is no SQL"""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in SQL_CALLS
    return isinstance(func, ast.Attribute) and func.attr in SQL_CALLS and not isinstance(func.value, ast.Constant)


def _core_columns(tree: ast.AST) -> Set[str]:
    """Names bound to the columns of a Core table, `T = table_of(Model).c`: their attributes are typed columns"""
    return {target.id for node in ast.walk(tree) if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Attribute) and node.value.attr == "c"
            for target in node.targets if isinstance(target, ast.Name)}


def _is_typed_sql(node: ast.expr, core: Set[str]) -> bool:
    """A side that makes the comparison a typed SQL expression already: col(...), func.x(...), a Core column
    (x.c.name, or T.name where T = x.c)"""
    if isinstance(node, ast.Call):
        func = node.func
        return (isinstance(func, ast.Name) and func.id == "col") or (
            isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "func")
    if isinstance(node, (ast.Attribute, ast.Subscript)):
        return (isinstance(node.value, ast.Attribute) and node.value.attr == "c") or (
            isinstance(node.value, ast.Name) and node.value.id in core)
    return False


def _sql_operands(node: ast.expr) -> Iterator[ast.Compare]:
    """The comparisons an argument of a SQL call hands to SQL: the argument itself, the elements of a tuple, list or
    starred argument (case whens), the branches of an IfExp and the element of a comprehension, through ~. Never the
    test of an IfExp, the ifs of a comprehension, a lambda or the arguments of a call (a nested SQL call is scanned
    as a call of its own): those comparisons run in Python."""
    if isinstance(node, ast.Compare):
        yield node
    elif isinstance(node, (ast.Tuple, ast.List)):
        for element in node.elts:
            yield from _sql_operands(element)
    elif isinstance(node, ast.Starred):
        yield from _sql_operands(node.value)
    elif isinstance(node, ast.IfExp):
        yield from _sql_operands(node.body)
        yield from _sql_operands(node.orelse)
    elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        yield from _sql_operands(node.elt)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
        yield from _sql_operands(node.operand)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.BitOr)):
        yield from _sql_operands(node.left)
        yield from _sql_operands(node.right)


class _Scanner(ast.NodeVisitor):
    """Walks a module scope by scope: an alias binds in the function that makes it (and the functions inside it)"""

    def __init__(self, names: Dict[str, type], core: Set[str]) -> None:
        self.names = [names]
        self.core = core
        self.functions = ["<module>"]
        self.found: Dict[ast.expr, Tuple[str, str]] = {}

    def scan(self, tree: ast.Module) -> List[Finding]:
        self.names[0] = {**self.names[0], **_aliases(tree, self.names[0])}
        self.generic_visit(tree)
        return sorted(Finding(side.lineno, ast.unparse(side), function, rule)
                      for side, (function, rule) in self.found.items())

    def _scope(self, node: ast.AST, name: str) -> None:
        outer = self.names[-1]
        self.names.append({**outer, **_aliases(node, outer)})
        self.functions.append(name)
        self.generic_visit(node)
        self.functions.pop()
        self.names.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scope(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scope(node, node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope(node, node.name)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._scope(node, self.functions[-1])

    def visit_Compare(self, node: ast.Compare) -> None:
        if any(isinstance(op, SQL_OPERATORS) for op in node.ops):
            for side in [node.left, *node.comparators]:
                if _is_model_attribute(side, self.names[-1]):
                    self.found.setdefault(side, (self.functions[-1], "model"))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _is_sql_call(node):
            for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
                for compare in _sql_operands(argument):
                    self._unresolved(compare)
        self.generic_visit(node)

    def _unresolved(self, node: ast.Compare) -> None:
        """Inside the arguments of a SQL call, `name.column` where name is no known model (a model in a variable or a
        parameter) and column is the name of a mapped column of some table model, in a comparison no side of which is
        typed SQL already"""
        sides = [node.left, *node.comparators]
        if not any(isinstance(op, SQL_OPERATORS) for op in node.ops):
            return
        if any(_is_typed_sql(side, self.core) for side in sides):
            return
        for side in sides:
            if (isinstance(side, ast.Attribute) and isinstance(side.value, ast.Name)
                    and side.value.id not in self.names[-1] and side.attr in MAPPED_COLUMNS):
                self.found.setdefault(side, (self.functions[-1], "variable"))


def plain_comparisons(source: str, module: str, is_package: bool = False) -> List[Finding]:
    """Every side of a SQL comparison that is a model attribute not wrapped in col(): a known model (imported, defined
    or aliased) anywhere, and inside the arguments of a SQL call also a model in a variable (`_Scanner._unresolved`)"""
    tree = ast.parse(source)
    names = _model_names(tree, module, module if is_package else module.rpartition(".")[0])
    return _Scanner(names, _core_columns(tree)).scan(tree)


def test_model_attributes_are_compared_through_col():
    offenders = []
    deliberate = set()
    scanned: Counter[Path] = Counter()
    for root in (BACKEND_DIR, TESTS_DIR):
        for path in sorted(root.rglob("*.py")):
            if EXCLUDED_DIR in path.parents:
                continue
            scanned[root] += 1
            relative = path.relative_to(PROJECT_ROOT).as_posix()
            source = path.read_text(encoding="utf-8-sig")
            for found in plain_comparisons(source, _module_of(path), is_package=path.name == "__init__.py"):
                if (relative, found.function) in DELIBERATE_PLAIN:
                    deliberate.add((relative, found.function))
                else:
                    offenders.append(f"{relative}:{found.line}: {found.text} (in {found.function})")
    # a wrong root would make the walk pass empty
    assert scanned[BACKEND_DIR] > 100 and scanned[TESTS_DIR] > 100, scanned
    assert deliberate == DELIBERATE_PLAIN, "an entry of DELIBERATE_PLAIN no longer matches: remove it"
    assert offenders == [], "wrap the model attribute in col() (sqlmodel):\n" + "\n".join(offenders)


SAMPLE_MODULE = "app.backend.services.sample"
ROLE = "from app.backend.models.role import Role\n"


def found_in(source: str, module: str = SAMPLE_MODULE, is_package: bool = False) -> List[str]:
    return [f"{found.line}: {found.text}" for found in plain_comparisons(source, module, is_package=is_package)]


@pytest.mark.parametrize("source, expected", [
    ("from app.backend.models.user import User\nq = select(User).where(User.id == 3)", ["2: User.id"]),
    ("from app.backend.models.user import User\nq = select(User).where(3 != User.id)", ["2: User.id"]),
    ("from app.backend.models.user import User as U\nq = and_(U.id > 1, U.id <= 9)", ["2: U.id", "2: U.id"]),
    ("from app.backend.models import Post, User\nq = join(Post, User, Post.id == User.id)",
     ["2: Post.id", "2: User.id"]),
    (ROLE + "r = aliased(Role)\nq = r.builtin_key == 'x'", ["3: r.builtin_key"]),
    (ROLE + "from sqlalchemy import orm\nr = orm.aliased(Role)\nq = r.builtin_key == 'x'", ["4: r.builtin_key"]),
    (ROLE + "import sqlalchemy as sa\nr = sa.orm.aliased(Role)\nq = r.builtin_key == 'x'", ["4: r.builtin_key"]),
    (ROLE + "r: Any = aliased(Role)\nq = r.builtin_key == 'x'", ["3: r.builtin_key"]),
    (ROLE + "a, b = aliased(Role), aliased(Role)\nq = a.builtin_key == b.builtin_key",
     ["3: a.builtin_key", "3: b.builtin_key"]),
    (ROLE + "def f():\n    r = aliased(Role)\n    return r.builtin_key == 'x'\n"
     "def g(r):\n    return r.builtin_key == 'x'", ["4: r.builtin_key"]),
    (ROLE + "def f():\n    r = aliased(Role)\n    def g():\n        return r.builtin_key == 'x'",
     ["5: r.builtin_key"]),
    ("from app.backend.models.post import Post\nq = Post.online_user_count > 0", ["2: Post.online_user_count"]),
    ("def f(model, row_id):\n    return select(model).where(model.id == row_id)", ["2: model.id"]),
    ("table = Post if kind else ScopeGroup\nq = select(table.name).where(table.id == int(found))", ["2: table.id"]),
    ("q = select(X).where(or_(*(table.post_id > 3 for table in tables)))", ["1: table.post_id"]),
    ("q = select(X).where(table.id == 1 if criteria.status == 'x' else true())", ["1: table.id"]),
    ("q = select(X).where(~(table.id == 1) & (other.post_id > 2) | not_(model.user_id < 3))",
     ["1: model.user_id", "1: other.post_id", "1: table.id"]),
    ("q = select(X).where(case((table.id == 1, 'a'), else_='b') == 'a')", ["1: table.id"]),
    ("q = select(X).where(col(X.a) == 1 if criteria.status == 'x' else true())", []),
    ("q = select(X).where(and_(*[col(X.id) == 1 for d in rows if d.id == 3]))", []),
    ("q = select(X).where(col(X.id).in_([r.id for r in rows if r.user_id == 3]))", []),
    ("q = select(X).where(col(X.id).in_(filter(lambda r: r.id == 3, rows)))", []),
    ("q = select(X).where(col(X.n) == len([r for r in rows if r.id == 3]))", []),
    ("from app.backend.models.user import User\nq = select(User).where(col(User.id) == 3)", []),
    ("q = select(model).where(col(model.id) == user.id)", []),
    ("T = table_of(OutboxEvent).c\nq = select(T.id).where(T.id < row.id)", []),
    ("q = select(table).where(table.c.id == row.id, table.c['post_id'] == row.post_id)", []),
    ("q = select(X).having(func.count(X.id) > row.id)", []),
    ("s = ', '.join(str(r.id) for r in rows if r.id == 3)", []),
    ("ok = row.id == 3", []),
    ("q = select(X).where(row.not_a_column == 3)", []),
    ("from app.backend.models.user import User\nok = user.id == 3 and User.__name__ == 'User'", []),
    ("from app.backend.models.user import User\nok = User.id in ids or User.id is None", []),
    ("User = object\nq = User.id == 3", []),
], ids=["eq", "reversed", "alias", "both-sides", "aliased", "orm-aliased", "sa-orm-aliased", "annotated-aliased",
        "tuple-aliased", "aliased-per-function", "aliased-in-closure", "column-property", "class-in-parameter",
        "class-in-variable", "variable-in-generator", "ifexp-branch", "bitwise-and-not", "case-when",
        "ifexp-test", "comprehension-if", "call-argument", "lambda-body", "non-sql-call", "col","typed-side", "core-columns-name", "core-columns-chain",
        "func-side", "str-join", "outside-sql-call", "not-a-column", "instance", "in-is", "not-a-model"])
def test_the_guard_finds_plain_comparisons(source, expected):
    assert found_in(source) == expected


def test_the_guard_resolves_relative_imports_of_the_models():
    source = "from .user import User\nq = User.id == 3"
    assert found_in(source, "app.backend.models.sample") == ["2: User.id"]
    assert found_in(source, "app.backend.models", is_package=True) == ["2: User.id"]


def test_the_guard_names_the_function_of_a_finding():
    source = "def f(model):\n    return select(model).where(model.id == 3)"
    assert plain_comparisons(source, SAMPLE_MODULE) == [Finding(2, "model.id", "f", "variable")]
