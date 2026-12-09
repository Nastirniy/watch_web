"""The Docker build context never carries key material or environment files: .dockerignore excludes them wherever they
lie (plan 2026-12-08 backlog, task S2). The owner keeps test credentials in files on the development machine
(certificates/, a git-ignored helper): the image must not pick them up."""
import os
import re
from typing import List, Tuple

from tests.paths import PROJECT_ROOT

DOCKERIGNORE = PROJECT_ROOT / ".dockerignore"
KEY_MATERIAL = re.compile(r"\.(key|p12|pfx|pem)$", re.IGNORECASE)
ENV_FILES = {".env", "signer.env"}
SKIPPED_DIRS = {".git", "venv", "node_modules", "__pycache__"}


def _rules() -> List[Tuple[bool, re.Pattern[str]]]:
    """(excludes, regex) per .dockerignore line, in order, the Docker way: `**` any number of folders, `*` and `?`
    within one name, a leading `!` re-includes, a match of a folder excludes everything in it"""
    rules = []
    for raw in DOCKERIGNORE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        excludes = not line.startswith("!")
        pattern = line.lstrip("!").strip("/")
        regex = ""
        index = 0
        while index < len(pattern):
            if pattern.startswith("**/", index):
                regex, index = regex + "(?:.*/)?", index + 3
            elif pattern.startswith("**", index):
                regex, index = regex + ".*", index + 2
            elif pattern[index] == "*":
                regex, index = regex + "[^/]*", index + 1
            elif pattern[index] == "?":
                regex, index = regex + "[^/]", index + 1
            else:
                regex, index = regex + re.escape(pattern[index]), index + 1
        rules.append((excludes, re.compile(regex)))
    return rules


def _excluded(relative: str, rules: List[Tuple[bool, re.Pattern[str]]]) -> bool:
    parts = relative.split("/")
    prefixes = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
    excluded = False
    for excludes, regex in rules:
        if any(regex.fullmatch(prefix) for prefix in prefixes):
            excluded = excludes
    return excluded


def test_key_material_and_env_files_are_excluded_wherever_they_lie():
    rules = _rules()
    for relative in ("certificates/admin.key", "certificates/user.p12", "app/server.pem", "app/sub/dir/ca.KEY",
                     "deploy/pki/client.pfx", "docs/superpowers/live-test/x.p12", "a.key", ".env", "signer.env",
                     "deploy/.env", "app/signer.env"):
        assert _excluded(relative, rules), f".dockerignore lets {relative} into the image"


def test_no_file_of_this_checkout_with_key_material_reaches_the_build_context():
    """The real tree too: a key file anywhere in the checkout (the development machine keeps some) stays out"""
    rules = _rules()
    leaking = []
    for folder, dirs, files in os.walk(PROJECT_ROOT):
        dirs[:] = [name for name in dirs if name not in SKIPPED_DIRS]
        for name in files:
            if KEY_MATERIAL.search(name) or name in ENV_FILES:
                relative = os.path.relpath(os.path.join(folder, name), PROJECT_ROOT).replace(os.sep, "/")
                if not _excluded(relative, rules):
                    leaking.append(relative)
    assert leaking == []


def test_the_matcher_keeps_what_the_image_needs():
    rules = _rules()
    for relative in ("app/backend/main.py", "app/config.toml", "requirements.txt", "alembic.ini"):
        assert not _excluded(relative, rules), relative


def test_dockerignore_has_no_junk_lines():
    lines = {line.strip() for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()}
    assert not lines & {"nul", "=11.0.0"}, "stray lines from a shell redirect and a pip command"
