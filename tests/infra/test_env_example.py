"""Every variable a compose file requires (${VAR:?message}) is a line of .env.example, set or commented out"""
import re

import pytest

from tests.paths import PROJECT_ROOT

COMPOSE_FILES = sorted(PROJECT_ROOT.glob("docker-compose*.yml"))
REQUIRED = re.compile(r"\$\{([A-Z][A-Z0-9_]*):\?")


def required_variables() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in COMPOSE_FILES:
        for name in REQUIRED.findall(path.read_text(encoding="utf-8")):
            found.setdefault(name, []).append(path.name)
    return found


def example_variables() -> set[str]:
    names: set[str] = set()
    for line in (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        match = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=", line)
        if match:
            names.add(match.group(1))
    return names


def test_compose_files_are_found() -> None:
    assert len(COMPOSE_FILES) >= 4
    assert "WATCH_WEB_TAG" in required_variables()


@pytest.mark.parametrize("name", sorted(required_variables()))
def test_required_variable_is_in_the_example(name: str) -> None:
    assert name in example_variables(), (
        f"{name} is required by {required_variables()[name]} (${{{name}:?...}}) but .env.example has no line for it"
    )
