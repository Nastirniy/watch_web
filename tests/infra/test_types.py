"""The typed packages stay typed: mypy with the committed configuration finds nothing, with the pinned version and
no switch that turns checks off. The one switch: an installed package without types is Any (import-untyped); we
type only our code and never stub a package."""
import re
import subprocess
import sys
import tomllib

from tests.paths import PROJECT_ROOT


def test_mypy_is_clean():
    result = subprocess.run([sys.executable, "-m", "mypy"], cwd=PROJECT_ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_mypy_pin_matches_installed():
    pin = re.search(r"^mypy==(\S+)$", (PROJECT_ROOT / "requirements-dev.txt").read_text(), re.M).group(1)
    installed = subprocess.run([sys.executable, "-m", "mypy", "--version"], capture_output=True, text=True,
                               check=False).stdout.split()[1]
    assert pin == installed


def test_mypy_configuration_turns_nothing_off():
    mypy = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mypy"]
    assert not {"ignore_errors", "ignore_missing_imports", "exclude"} & set(mypy)
    assert mypy.get("disable_error_code") == ["import-untyped"], "only our code is typed: an untyped package is Any"
    assert mypy.get("overrides", []) == []
    assert mypy["warn_unused_ignores"] is True
    assert mypy.get("check_untyped_defs") is True,"the bodies of functions without annotations are checked too"
    assert mypy.get("disallow_incomplete_defs") is True, "a function annotated in part leaves the rest Any"
    assert mypy.get("disallow_untyped_defs") is True, "an unannotated function takes and returns Any"
    assert mypy.get("follow_imports") != "skip", "a skipped import is typed Any"
