"""Deployment files of the audit purge: the audit-purge tool service (a user of its own, the archive directory mounted
only there), the daily retention timer, the ids release.sh checks (DEPLOYMENT.md "Audit retention")"""
import re
import shlex
import subprocess
import sys

import yaml

from app.backend.config import AuditConfig
from tests.paths import PROJECT_ROOT

ROOT = PROJECT_ROOT
AUDIT_TEXT = (ROOT / "docker-compose.audit.yml").read_text(encoding="utf-8")
AUDIT = yaml.safe_load(AUDIT_TEXT)["services"]
SYSTEMD = ROOT / "deploy" / "systemd"
ARCHIVE_DIR = "${AUDIT_ARCHIVE_DIR:?set AUDIT_ARCHIVE_DIR in .env (see DEPLOYMENT.md)}"


def _unit_lines(name: str) -> list[str]:
    return [line.strip() for line in (SYSTEMD / name).read_text(encoding="utf-8").splitlines()]


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start:] if end < 0 else text[start:end]


def test_the_override_adds_only_the_tool_service():
    """The archive directory reaches no other service: the api can neither read the removed rows nor write there"""
    assert list(AUDIT) == ["audit-purge"]
    for path in sorted(ROOT.glob("docker-compose*.yml")):
        if path.name == "docker-compose.audit.yml":
            continue
        text = path.read_text(encoding="utf-8")
        assert "AUDIT_ARCHIVE_DIR" not in text and "AUDIT_UID" not in text and "AUDIT_GID" not in text, path.name
        assert "MYSETTINGS_AUDIT__ARCHIVE_DIR" not in text, path.name


def test_tool_service_only_on_demand():
    tool = AUDIT["audit-purge"]
    assert tool["profiles"] == ["tools"]
    assert tool["image"] == "watch-web:${WATCH_WEB_TAG:?set WATCH_WEB_TAG in .env (see RELEASE.md)}"
    assert tool["pull_policy"] == "never"
    assert tool["network_mode"] == "host"          # the database is on 127.0.0.1 of the host
    assert "ports" not in tool and "restart" not in tool and "group_add" not in tool
    assert tool["entrypoint"] == ["python", "-m", "app.backend.cli.audit"]
    assert tool["env_file"] == ".env"


def test_tool_runs_as_its_own_user():
    """The archives hold ip addresses, usernames and session ids: never MEDIA_UID (often the nginx user), never the
    backup, PKI or keyring ids (deploy/release.sh refuses shared ones)"""
    user = AUDIT["audit-purge"]["user"]
    assert user == "${AUDIT_UID:?set AUDIT_UID in .env (see DEPLOYMENT.md)}:" \
                   "${AUDIT_GID:?set AUDIT_GID in .env (see DEPLOYMENT.md)}"
    for other in ("MEDIA", "BACKUP", "PKI", "JWT"):
        assert other not in user


def test_archive_dir_is_the_only_mount_and_is_never_created_by_compose():
    tool = AUDIT["audit-purge"]
    assert tool["volumes"] == [{"type": "bind", "source": "${AUDIT_ARCHIVE_DIR}", "target": "${AUDIT_ARCHIVE_DIR}",
                                "bind": {"create_host_path": False}}]
    assert tool["environment"] == {"MYSETTINGS_AUDIT__ARCHIVE_DIR": ARCHIVE_DIR}


def test_base_compose_names_the_override():
    base = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "docker-compose.audit.yml" in base


def test_retention_timer_runs_daily_where_the_image_has_the_tool():
    """After a rollback to an image without the module the unit does nothing (the rule of the compose healthchecks);
    a service that cannot be started (a compose error, a missing variable or image) fails the unit: exit 255 of an
    ExecCondition is a failure, 1 to 254 a skip (systemd.service)"""
    lines = _unit_lines("watch-web-audit-retention.service")
    (gate,) = [line for line in lines if line.startswith("ExecCondition=")]
    assert "Type=oneshot" in lines and "Requires=docker.service" in lines
    assert any(line.startswith("WorkingDirectory=") for line in lines)
    words = shlex.split(gate.split("=", 1)[1])
    assert words[:2] == ["/bin/sh", "-c"] and len(words) == 3, "the script is one argument"
    assert "\\" not in gate, "systemd and sh both unescape: no backslash in the line"
    script = words[2].replace("$$", "$")        # systemd turns $$ into $
    probe = shlex.split(script[script.index("$(") + 2:script.index(") || exit 255")])
    assert probe[:8] == ["/usr/bin/docker", "compose", "run", "--rm", "-T", "--entrypoint", "python", "audit-purge"]
    assert probe[8] == "-c" and probe[10:] == ["app.backend.cli.audit"]
    # the probe itself: this code has the tool; a module that is not there prints the other answer, never an error
    answer = subprocess.run([sys.executable, "-c", probe[9], probe[10]], capture_output=True, text=True, cwd=ROOT)
    assert (answer.returncode, answer.stdout.strip()) == (0, "True")
    missing = subprocess.run([sys.executable, "-c", probe[9], "app.backend.cli.no_such_tool"], capture_output=True,
                             text=True, cwd=ROOT)
    assert (missing.returncode, missing.stdout.strip()) == (0, "False")
    # the verdicts of the script: the tool runs, no tool skips, anything else (docker failed, no answer) fails
    assert script.endswith('|| exit 255; case "$out" in True) exit 0;; False) exit 1;; *) exit 255;; esac')
    starts = [line for line in lines if line.startswith("ExecStart")]
    assert starts == ["ExecStart=/usr/bin/docker compose run --rm -T audit-purge retention"]
    assert lines.index(gate) < lines.index(starts[0])
    after = [value for line in lines if line.startswith("After=") for value in line.split("=", 1)[1].split()]
    # the age of a row is counted from the clock; after the backup of the night, so that one holds the rows
    assert {"docker.service", "time-sync.target", "watch-web-db-backup.service"} <= set(after)
    assert not any("time-sync.target" in line for line in lines if line.startswith(("Wants=", "Requires=")))
    timer = (SYSTEMD / "watch-web-audit-retention.timer").read_text(encoding="utf-8")
    for line in ("OnCalendar=*-*-* 04:15", "Persistent=true", "RandomizedDelaySec=15m", "WantedBy=timers.target"):
        assert re.search(rf"^{re.escape(line)}$", timer, re.MULTILINE), line


def test_settings_are_documented():
    env = (ROOT / "ENV.md").read_text(encoding="utf-8")
    for name in AuditConfig.model_fields:
        assert f"MYSETTINGS_AUDIT__{name.upper()}" in env, name
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in ("AUDIT_ARCHIVE_DIR=", "AUDIT_UID=", "AUDIT_GID=", "docker-compose.audit.yml"):
        assert name in example, name
    toml = (ROOT / "app" / "config.toml").read_text(encoding="utf-8")
    for name in AuditConfig.model_fields:
        assert re.search(rf"^{name} = ", _section(toml, "[audit]"), re.MULTILINE), name


def test_the_runbook_names_the_commands_and_the_directory():
    text = _section((ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8"), "## Audit retention")
    for words in ("docker compose run --rm audit-purge retention --dry-run",
                  "docker compose run --rm audit-purge purge --category",
                  "docker compose run --rm audit-purge list",
                  "docker compose run --rm audit-purge verify",
                  "install -d -m 0700 -o watch-web-audit -g watch-web-audit",
                  "watch-web-audit-retention.timer", "docker-compose.audit.yml", "MYSETTINGS_AUDIT__MIN_PURGE_AGE_DAYS",
                  "rows.jsonl.gz", "manifest.json", "audit.purge"):
        assert words in text, words
    assert "outside the project directory" in text


def test_audit_deployment_files_are_ascii():
    for name in ("docker-compose.audit.yml", "deploy/systemd/watch-web-audit-retention.service",
                 "deploy/systemd/watch-web-audit-retention.timer"):
        (ROOT / name).read_text(encoding="utf-8").encode("ascii")
