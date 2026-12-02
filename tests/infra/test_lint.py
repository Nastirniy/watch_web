"""The linter is part of the merge gate: ruff check with the committed configuration finds nothing, the ruff version
is the one pinned for developers and for pre-commit, and every suppression left in the code is a listed decision."""
import ast
import io
import re
import subprocess
import sys
import tokenize
import tomllib
from collections import Counter
from typing import Dict, Iterator, Tuple

from tests.paths import PROJECT_ROOT

# Every suppression in the code is a decision someone reviewed: (repo-relative path, directive) -> count.
# Temporary entries name the task that removes them.
ALLOWED_SUPPRESSIONS: Dict[Tuple[str, str], int] = {
    # Task 9: fixture imports between test modules
    ("tests/api/test_time_zones.py", "noqa:F401"): 1,
    ("tests/events/test_event_cleanup.py", "noqa:F401"): 1,
    ("tests/events/test_event_publish.py", "noqa:F401"): 1,
    ("tests/media/test_upload_archive_cancel.py", "noqa:F401"): 1,
    ("tests/media/test_upload_filenames_and_temp.py", "noqa:F401"): 1,
    ("tests/pki/test_certificate_routes.py", "noqa:F401"): 1,
    ("tests/units/test_post_archive.py", "noqa:F401"): 2,
    ("tests/units/test_queued_moves.py", "noqa:F401"): 1,
}
# Modules that may contain any failure with utils.containment.contained (CLAUDE.md, Errors: worker loops, the
# health report, documented best-effort probes; O1: the model fuzz test; the guard's own tests)
CONTAINMENT_USERS = {
    "app/backend/workers/media_worker.py", "app/backend/services/events/hub.py",
    "app/backend/services/events/starter.py", "app/backend/api/system/health.py",
    "app/backend/api/system/health_checks.py", "tests/units/test_units_model_fuzz.py",
    "tests/infra/test_containment.py",
}
# The global 500 handler is the one place that answers any failure instead of re-raising (CLAUDE.md, Errors)
BROAD_HANDLER_EXCEPTIONS = {"app/backend/errors/handlers.py"}
EXPECTED_SELECT = ["E4", "E7", "E9", "F", "W", "B", "BLE", "ASYNC", "PLE", "T10", "RUF013", "RUF100", "PGH003", "PGH004"]
EXPECTED_EXTEND_EXCLUDE =["venv", "app/backend/migrations/versions"]
FORBIDDEN_RUFF_KEYS = {"ignore", "extend-ignore", "external", "extend-per-file-ignores", "exclude"}
# Comments that switch a check off: line and file noqa, type and pyright ignores, mypy and isort file directives
NOQA = re.compile(r"(?i)#\s*(?:(ruff|flake8)\s*:\s*)?noqa\b(?:\s*:\s*([A-Z]+[0-9]+(?:[\s,]+[A-Z]+[0-9]+)*))?")
TYPE_IGNORE = re.compile(r"(?i)#\s*(?:type|pyright)\s*:\s*ignore\b(?:\[([^\]]*)\])?")
TOOL = re.compile(r"(?i)#\s*(mypy|isort)\s*:\s*(\S.*)")


def _tracked_python_files() -> Iterator[Tuple[str, str]]:
    """Files git tracks or would track: ignored folders (venv, docs/superpowers/live-test) are never read."""
    listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "--", "*.py"], cwd=PROJECT_ROOT,
                            capture_output=True, text=True, check=True).stdout.split("\n")
    for rel in sorted(filter(None, listed)):
        if not rel.startswith("app/backend/migrations/versions/") and (PROJECT_ROOT / rel).is_file():
            yield rel, (PROJECT_ROOT / rel).read_text(encoding="utf-8-sig")   # one test file starts with a BOM


def _directives(text: str) -> Iterator[str]:
    """Only real comments (tokenize), so a string that mentions noqa is not a suppression. Yields keys such as
    "noqa:F401", "ruff:noqa:F401", "noqa:*" (bare), "ignore:assignment", "ignore:*", "mypy:ignore-errors"."""
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type != tokenize.COMMENT:
            continue
        comment = token.string
        for match in NOQA.finditer(comment):
            prefix = f"{match.group(1).lower()}:" if match.group(1) else ""
            codes = re.split(r"[\s,]+", match.group(2).strip()) if match.group(2) else ["*"]
            yield from (f"{prefix}noqa:{code.upper()}" for code in codes)
        for match in TYPE_IGNORE.finditer(comment):
            codes = [code for code in re.split(r"[\s,]+", match.group(1) or "") if code] or ["*"]
            yield from (f"ignore:{code}" for code in codes)
        for match in TOOL.finditer(comment):
            yield f"{match.group(1).lower()}:{match.group(2).strip()}"


def test_ruff_check_is_clean():
    result = subprocess.run([sys.executable, "-m", "ruff", "check", "--no-cache", "--quiet", "."],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ruff_pins_agree():
    dev_pin = re.search(r"^ruff==(\S+)$", (PROJECT_ROOT / "requirements-dev.txt").read_text(), re.M).group(1)
    hook_rev = re.search(r"ruff-pre-commit\s+rev: v(\S+)", (PROJECT_ROOT / ".pre-commit-config.yaml").read_text()).group(1)
    installed = subprocess.run([sys.executable, "-m", "ruff", "--version"], capture_output=True, text=True).stdout.split()[1]
    assert dev_pin == hook_rev == installed


def test_every_suppression_is_listed():
    found: Counter = Counter()
    for rel, text in _tracked_python_files():
        for directive in _directives(text):
            found[(rel, directive)] += 1
    assert dict(found) == ALLOWED_SUPPRESSIONS


def test_ruff_configuration_has_no_rule_exceptions():
    ruff = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["ruff"]
    lint = ruff.get("lint", {})
    for table in (ruff, lint):
        assert not FORBIDDEN_RUFF_KEYS & set(table)
    assert lint.get("select") == EXPECTED_SELECT
    assert "per-file-ignores" not in ruff
    assert lint.get("per-file-ignores", {}) in ({}, {"tests/**": ["F811"]})     # Task 9 removes the F811 entry
    assert ruff.get("extend-exclude") == EXPECTED_EXTEND_EXCLUDE
    tracked = subprocess.run(["git", "ls-files", "ruff.toml", ".ruff.toml", "**/ruff.toml", "**/.ruff.toml"],
                             cwd=PROJECT_ROOT, capture_output=True, text=True, check=True).stdout
    assert tracked == ""                                                       # pyproject.toml is the only config


def test_hadolint_exceptions_are_listed():
    import yaml

    config = yaml.safe_load((PROJECT_ROOT / ".hadolint.yaml").read_text(encoding="utf-8"))
    assert set(config) == {"ignored"}
    assert config["ignored"] == ["DL3008", "DL3018"]


def test_broad_containment_only_where_allowed():
    users, suppressors = set(), set()
    for rel, text in _tracked_python_files():
        if rel == "app/backend/utils/containment.py":
            continue
        for node in ast.walk(ast.parse(text, filename=rel)):
            if isinstance(node, ast.ImportFrom) and (
                    node.module == "app.backend.utils.containment"
                    or (node.module == "app.backend.utils" and any(a.name == "containment" for a in node.names))):
                users.add(rel)
            elif isinstance(node, ast.Import) and any(a.name == "app.backend.utils.containment" for a in node.names):
                users.add(rel)
            elif (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "suppress"
                  and any(getattr(a, "id", "") in ("Exception", "BaseException") for a in node.args)):
                suppressors.add(rel)
    assert users <= CONTAINMENT_USERS
    assert suppressors == set()        # contextlib.suppress(Exception) is a broad catch too


def _is_broad(handler: ast.ExceptHandler) -> bool:
    """A bare except, Exception, BaseException, or a tuple holding one of them"""
    names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(n is None or getattr(n, "id", getattr(n, "attr", "")) in ("Exception", "BaseException") for n in names)


def test_broad_handlers_end_in_raise():
    """ruff BLE001 accepts a broad handler holding any `raise`, even a conditional one; the rule here is stricter:
    the last statement of the handler is a raise, so the failure always goes on (cleanup, then re-raise)."""
    swallowing = []
    for rel, text in _tracked_python_files():
        if rel == "app/backend/utils/containment.py" or rel in BROAD_HANDLER_EXCEPTIONS:
            continue
        for node in ast.walk(ast.parse(text, filename=rel)):
            if isinstance(node, ast.ExceptHandler) and _is_broad(node) and not isinstance(node.body[-1], ast.Raise):
                swallowing.append(f"{rel}:{node.lineno}")
    assert swallowing == []
