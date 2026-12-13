"""openpyxl and requests are development tools of tools/places: nothing under app/ imports them (the image has neither)"""
import ast

from tests.paths import BACKEND_DIR

FORBIDDEN = {"openpyxl", "requests"}


def test_nothing_under_app_imports_the_development_tools():
    found = []
    for path in sorted(BACKEND_DIR.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            found += [f"{path.name}: {name}" for name in names if name.split(".")[0] in FORBIDDEN]
    assert found == []
