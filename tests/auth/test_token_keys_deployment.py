"""Deployment files of the token keyring: the api's read-only mount, the jwt-keys tool service, the rotation timers,
and the separation from the PKI (DEPLOYMENT.md, "Token keys")"""
import ast
import re

import yaml

from tests.paths import PROJECT_ROOT

ROOT = PROJECT_ROOT
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.pki.yml", "docker-compose.backup.yml",
                 "docker-compose.backup-copy.yml")
BASE_TEXT = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
BASE = yaml.safe_load(BASE_TEXT)["services"]
SYSTEMD = ROOT / "deploy" / "systemd"
KEYS_DIR = "${JWT_KEYS_DIR:?set JWT_KEYS_DIR in .env (see DEPLOYMENT.md)}"
KEYS_GID = "${JWT_KEYS_GID:?set JWT_KEYS_GID in .env (see DEPLOYMENT.md)}"


def compose_services() -> dict[str, list[dict]]:
    """Every service of every compose file: name -> its definitions (an override adds one)"""
    services: dict[str, list[dict]] = {}
    for name in COMPOSE_FILES:
        for service, definition in yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))["services"].items():
            services.setdefault(service, []).append(definition)
    return services


def keys_volumes(definition: dict) -> list[str]:
    return [volume for volume in definition.get("volumes", []) if "JWT_KEYS_DIR" in volume]


def test_only_api_mounts_jwt_keys_dir():
    services = compose_services()
    mounting = sorted(name for name, definitions in services.items()
                      if any(keys_volumes(definition) for definition in definitions))
    assert mounting == ["api", "jwt-keys"]
    for name in ("pki-signer", "media-worker", "imgproxy", "db-backup", "migrate"):
        assert name in services, name
        assert "JWT_KEYS" not in str(services[name]), name
    assert keys_volumes(BASE["api"]) == ["${JWT_KEYS_DIR}:${JWT_KEYS_DIR}:ro"]
    assert keys_volumes(BASE["jwt-keys"]) == ["${JWT_KEYS_DIR}:${JWT_KEYS_DIR}"]
    assert BASE["api"]["environment"]["MYSETTINGS_SECURITY__JWT_KEYS_DIR"] == KEYS_DIR
    # neither directory inside the other, as far as the compose variables show
    for definitions in services.values():
        for definition in definitions:
            for volume in definition.get("volumes", []):
                assert not ("JWT_KEYS_DIR" in volume and "PKI_DIR" in volume), volume
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    keys_dir = re.search(r"^#? ?JWT_KEYS_DIR=(\S+)$", example, re.MULTILINE).group(1)
    pki_dir = re.search(r"^#? ?PKI_DIR=(\S+)$", example, re.MULTILINE).group(1)
    assert not keys_dir.startswith(pki_dir.rstrip("/") + "/") and not pki_dir.startswith(keys_dir.rstrip("/") + "/")


def test_api_joins_jwt_keys_group_not_media():
    assert BASE["api"]["group_add"] == [KEYS_GID]
    for definition in compose_services()["api"]:
        for group in definition.get("group_add", []):
            assert "MEDIA_GID" not in group, group
    tool = BASE["jwt-keys"]
    assert tool["user"] == "${JWT_KEYS_UID:?set JWT_KEYS_UID in .env (see DEPLOYMENT.md)}:" + KEYS_GID


def test_jwt_keys_service_is_networkless_without_env_file():
    tool = BASE["jwt-keys"]
    assert tool["network_mode"] == "none"
    assert "env_file" not in tool
    assert tool["environment"] == {"JWT_KEYS_DIR": KEYS_DIR}
    assert tool["profiles"] == ["tools"]
    assert tool["pull_policy"] == "never"
    assert tool["image"] == "watch-web:${WATCH_WEB_TAG:?set WATCH_WEB_TAG in .env (see RELEASE.md)}"
    assert tool["entrypoint"] == ["python", "-m", "app.backend.cli.jwt_keys"]
    assert "restart" not in tool and "healthcheck" not in tool and "group_add" not in tool
    text = str(tool)
    for name in ("PKI_DIR", "PKI_SOCKET_GID", "MEDIA_GID", "MEDIA_UID", "MEDIA_ROOT", "signer"):
        assert name not in text, name


def imported_modules(path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def test_token_key_code_and_pki_do_not_import_each_other():
    backend = ROOT / "app" / "backend"
    token_files = [backend / "auth" / "token_keys.py", backend / "auth" / "token_signing.py",
                   backend / "cli" / "jwt_keys.py"]
    pki_prefixes = ("app.backend.pki", "app.backend.signer")
    for path in token_files:
        for module in imported_modules(path):
            assert not module.startswith(pki_prefixes), f"{path.name} imports {module}"
    token_modules = ("app.backend.auth.token_keys", "app.backend.auth.token_signing", "app.backend.cli.jwt_keys")
    pki_files = [*(backend / "pki").rglob("*.py"), *(backend / "signer").rglob("*.py")]
    assert pki_files
    for path in pki_files:
        for module in imported_modules(path):
            assert not module.startswith(token_modules), f"{path} imports {module}"


def test_previous_release_env_kept():
    """The previous release (HS256) reads MYSETTINGS_SECURITY__SECRET_KEY; a rollback to it runs on this .env"""
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    index = next(number for number, line in enumerate(lines) if line.startswith("MYSETTINGS_SECURITY__SECRET_KEY="))
    comment = " ".join(lines[max(0, index - 3):index]).lower()
    assert "rollback" in comment and "previous release" in comment, comment
    for name in ("JWT_KEYS_DIR=", "JWT_KEYS_UID=", "JWT_KEYS_GID="):
        assert any(line.startswith(name) for line in lines), name


def unit_lines(name: str) -> list[str]:
    return [line.strip() for line in (SYSTEMD / name).read_text(encoding="utf-8").splitlines()]


def test_rotation_timer_gates_on_module():
    """Both units run the tool only where the image has it: after a rollback to an image without the module they
    do nothing (the rule of the compose healthchecks)"""
    gate = "ExecCondition=/usr/bin/docker compose run --rm -T --entrypoint python jwt-keys -c " \
           "\"import importlib.util,sys; sys.exit(importlib.util.find_spec('app.backend.cli.jwt_keys') is None)\""
    expected_runs = {
        "watch-web-jwt-rotate.service": ["rotate", "prune"],
        "watch-web-jwt-prune.service": ["prune"],
    }
    for name, commands in expected_runs.items():
        lines = unit_lines(name)
        assert "Type=oneshot" in lines and "Requires=docker.service" in lines, name
        assert any(line.startswith("WorkingDirectory=") for line in lines), name
        assert lines.count(gate) == 1, name
        starts = [line for line in lines if line.startswith("ExecStart")]
        assert starts == [f"ExecStart=/usr/bin/docker compose run --rm -T jwt-keys {command}" for command in commands]
        assert lines.index(gate) < lines.index(starts[0]), name
    rotate = unit_lines("watch-web-jwt-rotate.timer")
    for line in ("OnCalendar=monthly", "Persistent=true", "RandomizedDelaySec=1h", "WantedBy=timers.target"):
        assert line in rotate, line
    prune = unit_lines("watch-web-jwt-prune.timer")
    for line in ("OnCalendar=daily", "Persistent=true", "WantedBy=timers.target"):
        assert line in prune, line


def test_token_keys_files_are_ascii():
    for name in ("watch-web-jwt-rotate.service", "watch-web-jwt-rotate.timer", "watch-web-jwt-prune.service",
                 "watch-web-jwt-prune.timer"):
        (SYSTEMD / name).read_bytes().decode("ascii")
    for name in ("DEPLOYMENT.md", "ENV.md"):
        (ROOT / name).read_bytes().decode("ascii")
