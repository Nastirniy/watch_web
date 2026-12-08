"""Deployment files of the token keyring: the api's read-only mount, the jwt-keys tool service, the rotation timers,
and the separation from the PKI (DEPLOYMENT.md, "Token keys")"""
import ast
import re
import shlex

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


def keys_volumes(definition: dict) -> list:
    return [volume for volume in definition.get("volumes", []) if "JWT_KEYS_DIR" in str(volume)]


def keyring_mount(read_only: bool) -> dict:
    """The long syntax with create_host_path false: compose refuses a missing directory instead of creating it as
    root (0755), where the tool could not write"""
    mount = {"type": "bind", "source": "${JWT_KEYS_DIR}", "target": "${JWT_KEYS_DIR}",
             "bind": {"create_host_path": False}}
    if read_only:
        mount["read_only"] = True
    return mount


def test_only_api_mounts_jwt_keys_dir():
    services = compose_services()
    mounting = sorted(name for name, definitions in services.items()
                      if any(keys_volumes(definition) for definition in definitions))
    assert mounting == ["api", "jwt-keys"]
    for name in ("pki-signer", "media-worker", "imgproxy", "db-backup", "migrate"):
        assert name in services, name
        assert "JWT_KEYS" not in str(services[name]), name
    assert keys_volumes(BASE["api"]) == [keyring_mount(read_only=True)]
    assert keys_volumes(BASE["jwt-keys"]) == [keyring_mount(read_only=False)]
    assert BASE["api"]["environment"]["MYSETTINGS_SECURITY__JWT_KEYS_DIR"] == KEYS_DIR
    # neither directory inside the other, as far as the compose variables show
    for definitions in services.values():
        for definition in definitions:
            for volume in definition.get("volumes", []):
                assert not ("JWT_KEYS_DIR" in str(volume) and "PKI_DIR" in str(volume)), volume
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


def unit_values(name: str, key: str) -> list[str]:
    """Every value of `key=` in the unit, space-separated lists split"""
    return [value for line in unit_lines(name) if line.startswith(key + "=")
            for value in line.split("=", 1)[1].split()]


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
        words = shlex.split(gate.split("=", 1)[1])
        assert words[:8] == ["/usr/bin/docker", "compose", "run", "--rm", "-T", "--entrypoint", "python", "jwt-keys"]
        assert words[8] == "-c" and len(words) == 10, words
        assert words[9] == "import importlib.util,sys; sys.exit(importlib.util.find_spec('app.backend.cli.jwt_keys') " \
                           "is None)", "the script is one argument"
    rotate = unit_lines("watch-web-jwt-rotate.timer")
    for line in ("OnCalendar=monthly", "Persistent=true", "RandomizedDelaySec=1h", "WantedBy=timers.target"):
        assert line in rotate, line
    prune = unit_lines("watch-web-jwt-prune.timer")
    for line in ("OnCalendar=daily", "Persistent=true", "WantedBy=timers.target"):
        assert line in prune, line


def test_timers_are_ordered_and_wait_for_the_clock():
    """After a power-off both timers catch up at boot (Persistent): prune waits for rotate (the writer lock waits
    only 10 s, then refuses the loser), and both are ordered after time-sync.target (a clock ahead at boot would store times that new
    processes refuse once NTP steps it back). Ordered only, never pulled in (systemd.special): a wait service that
    never finishes would hold every OnCalendar timer of the server, the backup and the CRL refresh included"""
    for name in ("watch-web-jwt-rotate.service", "watch-web-jwt-prune.service"):
        assert "time-sync.target" not in unit_values(name, "Wants") + unit_values(name, "Requires"), name
        assert "time-sync.target" in unit_values(name, "After"), name
        assert "docker.service" in unit_values(name, "After"), name
    assert "watch-web-jwt-rotate.service" in unit_values("watch-web-jwt-prune.service", "After")
    assert "watch-web-jwt-prune.service" not in unit_values("watch-web-jwt-rotate.service", "After")
    tokens = section((ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8"), "## Token keys")
    # a wait service only with a reachable time source, always with a timeout that releases the timers
    assert "sudo systemctl enable systemd-time-wait-sync" not in tokens.split("only with a reachable time source")[0]
    assert "only with a reachable time source" in tokens
    assert "/etc/systemd/system/systemd-time-wait-sync.service.d/timeout.conf" in tokens
    assert "TimeoutStartSec=5min" in tokens


def section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start:] if end < 0 else text[start:end]


def test_first_upgrade_runs_the_tool_from_the_new_release():
    """Before the deploy .env still names the running release, which has no jwt_keys tool"""
    upgrade = (ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8")
    upgrade = upgrade[upgrade.index("Upgrading to token keys"):]
    assert "WATCH_WEB_TAG=<new tag> docker compose run --rm jwt-keys init" in upgrade
    assert "WATCH_WEB_TAG=<new tag> docker compose run --rm jwt-keys status" in upgrade
    release = (ROOT / "RELEASE.md").read_text(encoding="utf-8")
    assert "WATCH_WEB_TAG=<new tag> docker compose run --rm jwt-keys status" in section(release, "## Preconditions")


def test_keyring_env_lines_come_before_the_new_compose_files():
    """Every compose command interpolates ${JWT_KEYS_*:?...}: unpacked before .env has the lines, the backup timer,
    the CRL refresh and the restore stop. The runbook adds them first"""
    move = section((ROOT / "RELEASE.md").read_text(encoding="utf-8"), "## Move a release to the server")
    assert move.index("JWT_KEYS_DIR") < move.index("tar -xzf"), "the .env lines come before unpacking"
    upgrade = (ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8")
    upgrade = upgrade[upgrade.index("Upgrading to token keys"):]
    assert upgrade.index("JWT_KEYS_DIR") < upgrade.index("tar -xzf")


def test_upgrade_installs_the_nginx_limits():
    """The login and refresh limits are a zone (nginx-http.conf, http context) and its use (nginx-app.conf,
    locations): unpacking the release files installs neither, so the upgrade copies both together, after a backup of
    the installed files, then nginx -t and a reload (a location naming a zone nginx does not have fails nginx -t)"""
    deployment = section((ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8"), "## Token keys")
    upgrade = deployment[deployment.index("Upgrading to token keys (the release after"):]
    for text, where in ((upgrade, "DEPLOYMENT.md upgrade"),
                        (section((ROOT / "RELEASE.md").read_text(encoding="utf-8"), "## Move a release to the server"),
                         "RELEASE.md move")):
        for needed in ("nginx-http.conf", "nginx-app.conf", "/etc/nginx/conf.d/00-watch-web-http.conf",
                       "/etc/nginx/snippets/watch-web-app.conf", "sudo nginx -t", "sudo systemctl reload nginx"):
            assert needed in text, f"{where}: {needed}"
        backup = text.index("watch-web-http.conf.before-")
        assert backup < text.index("sudo cp nginx-http.conf"), f"{where}: the backup comes first"
        assert backup < text.index("sudo cp nginx-app.conf"), f"{where}: the backup comes first"
        assert text.index("sudo cp nginx-app.conf") < text.index("sudo nginx -t"), where
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    entry = changelog[changelog.index("## Token signing: Ed25519 keys with rotation"):]
    entry = entry[:entry.index("\n## ", 1)]
    assert "nginx-http.conf" in entry and "nginx-app.conf" in entry and "nginx -t" in entry


def test_api_side_check_is_documented():
    """jwt-keys check runs as the owner (it passes 0600 or a wrong group); the api-side command is release.sh's"""
    deployment = section((ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8"), "## Token keys")
    assert "docker compose run --rm --no-deps -T --entrypoint python api -m app.backend.cli.jwt_keys check" in deployment
    assert "WATCH_WEB_TAG=<new tag> docker compose run --rm --no-deps -T --entrypoint python api -m " \
           "app.backend.cli.jwt_keys check" in deployment, "before the first deploy .env names a release without it"


def test_cross_references_and_env_example_comment():
    release = (ROOT / "RELEASE.md").read_text(encoding="utf-8")
    assert '("Move a release to the server", steps 3 and 4)' in release
    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    index = next(number for number, line in enumerate(example) if line.startswith("JWT_KEYS_DIR="))
    comment = " ".join(example[max(0, index - 5):index])
    for word in ("project directory", "PKI_DIR", "MEDIA_ROOT", "NGINX_UPLOAD_TEMP", "BACKUP_DIR", "must exist",
                 "0750"):
        assert word in comment, word


def test_token_keys_files_are_ascii():
    """release.sh, RELEASE.md and .env.example are also covered by tests/infra/test_release_script.py and
    tests/pki/test_pki_deployment.py; CHANGELOG.md holds Ukrainian report text, so only its token keys entry"""
    for name in ("watch-web-jwt-rotate.service", "watch-web-jwt-rotate.timer", "watch-web-jwt-prune.service",
                 "watch-web-jwt-prune.timer"):
        (SYSTEMD / name).read_bytes().decode("ascii")
    for name in ("DEPLOYMENT.md", "ENV.md", "RELEASE.md", ".env.example", "deploy/release.sh", "docker-compose.yml"):
        (ROOT / name).read_bytes().decode("ascii")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    start = changelog.index("## Token signing: Ed25519 keys with rotation")
    changelog[start:changelog.index("\n## ", start + 1)].encode("ascii")


def test_docs_list_the_keyring_files():
    deployment = (ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8")
    env = (ROOT / "ENV.md").read_text(encoding="utf-8")
    for name in ("keyring.json", "<kid>.key", "<kid>.pub", ".lock"):
        assert name in deployment, name
        assert name in env, name


def test_docs_diff_nginx_files_without_line_endings():
    """An installed copy with CRLF endings marks every line of a plain diff"""
    for name in ("DEPLOYMENT.md", "RELEASE.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        diffs = [line for line in text.splitlines() if "diff " in line and "/etc/nginx/" in line]
        assert len(diffs) == 2, name
        for line in diffs:
            assert "--strip-trailing-cr" in line, line


def test_upgrade_block_checks_the_keyring_as_the_api():
    text = (ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8")
    block = text[text.index("Upgrading to token keys"):]
    block = block[:block.index("## Application containers")]
    assert "docker compose run --rm --no-deps -T --entrypoint python api -m app.backend.cli.jwt_keys check" in block
