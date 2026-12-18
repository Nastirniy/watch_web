"""Every module of app/ imports on its own: a removed import that another module re-exported shows here, also for
modules no other test imports (CLI, worker, signer). The list comes from the files, so every xdist worker collects
the same tests."""
import ast
import importlib
import subprocess
import sys
from typing import List

import pytest

from tests.paths import APP_DIR, BACKEND_DIR, PROJECT_ROOT

# Imported first, alone, in a fresh interpreter: inside the suite every module is already loaded, so an import cycle
# that leaves a module half initialised shows only cold (utils/row_locks.py <- models <- auth/session/sessions.py; auth/session/sessions.py
# imported first used to leave models half initialised: its liveness condition now lives in models/session_liveness.py)
COLD_IMPORTS = [
    "app.backend.auth.session.sessions",
    "app.backend.models.session_liveness",
    "app.backend.utils.row_locks",
    "app.backend.services.scope.groups",
    "app.backend.utils.columns",
    "app.backend.models.presence_properties",
    "app.backend.filters.simple_engine",
]

# Run code at import by design: the alembic environment (needs an alembic context)
EXCLUDED = {"app.backend.migrations.env"}


def backend_modules() -> List[str]:
    names = []
    for path in APP_DIR.rglob("*.py"):
        parts = path.relative_to(PROJECT_ROOT).with_suffix("").parts
        if "__pycache__" in parts or parts[-1] == "__main__" or "versions" in parts and "migrations" in parts:
            continue
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        if name not in EXCLUDED:
            names.append(name)
    return sorted(set(names))


@pytest.mark.parametrize("name", backend_modules())
def test_every_backend_module_imports(name):
    importlib.import_module(name)


@pytest.mark.parametrize("name", COLD_IMPORTS)
def test_module_imports_cold(name):
    result = subprocess.run([sys.executable, "-c", f"import {name}"], cwd=PROJECT_ROOT, capture_output=True,
                            text=True, check=False, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


def test_models_package_imports_every_model_module():
    """Tables register on the metadata when their module is imported; models/__init__.py is the one place that
    imports them all (migrations and database.py rely on it, without a star import)."""
    models_dir = BACKEND_DIR / "models"
    tree = ast.parse((models_dir / "__init__.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 1:
            imported.update(alias.name for alias in node.names)
    modules = {path.stem for path in models_dir.glob("*.py") if path.stem != "__init__"}
    assert modules - imported == set()
