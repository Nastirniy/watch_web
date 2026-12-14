"""deploy/release.sh, run in a temporary project directory with stub `docker` and `git` on PATH (RELEASE.md).

The stubs record every call and answer from rules: a rule is a shell glob matched against the arguments, an exit
code and an output. No real docker is touched. Runs wherever a POSIX sh exists (Git for Windows' sh included).
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.paths import PROJECT_ROOT

SCRIPT = PROJECT_ROOT / "deploy" / "release.sh"
SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX sh")

TAG_OLD = "2026.11.20-73a93fa"
TAG_NEW = "2026.11.24-2a8c1e7"
IMGPROXY = "ghcr.io/imgproxy/imgproxy:v3.31.4"
IMGPROXY_ID = "sha256:" + "ab" * 32
TOKEN_KEYS_CHECK = "compose run --rm --no-deps -T --entrypoint python api -m app.backend.cli.jwt_keys check"
MEDIA_PROBE = "compose run --rm --no-deps -T --name watch-web-media-probe-* --entrypoint sh api -c"
MEDIA_PROOF = "compose run --rm --no-deps -T --entrypoint python api -m app.backend.cli.media_tools check-media-root --prove"
TOKEN_KEYS_GATE = "compose run --rm --no-deps -T --entrypoint python api -c"

STUB = r'''#!/bin/sh
args="$*"
printf '%s\n' "$args" >> "$STUB_DIR/calls.log"
printf '%s|%s\n' "${WATCH_WEB_TAG:-}" "$args" >> "$STUB_DIR/env.log"
case "$args" in
  "compose run"*) cat > /dev/null ;;   # compose run stays interactive with -T: it reads the script's stdin
esac
for rule in "$STUB_DIR"/rules/*; do
  [ -f "$rule" ] || continue
  pattern=$(sed -n 1p "$rule")
  case "$args" in
    $pattern)
      code=$(sed -n 2p "$rule")
      sed -n '3,$p' "$rule"
      exit "$code";;
  esac
done
exit 0
'''


class Project:
    def __init__(self, root: Path):
        self.root = root
        self.stub = root / "stub"
        self.bin = root / "bin"
        self.backups = root / "backups"
        self.keys = root / "jwt"   # the token keyring directory must exist on the host (release.sh refuses otherwise)
        self.keys_dir = self.keys.as_posix()
        self.media = root / "media"   # MEDIA_ROOT; the probe runs in a container (the stub), the host never reads it
        for directory in (self.stub / "rules", self.bin, self.root / "deploy", self.backups, self.keys):
            directory.mkdir(parents=True, exist_ok=True)
        for name in ("docker", "git"):
            path = self.bin / name
            path.write_text(STUB, newline="\n")
            path.chmod(0o755)
        self.count = 0
        self.env_text = (
            "# watch-web\n"
            "MYSETTINGS_DATABASE__PASSWORD=secret\n"
            f"WATCH_WEB_TAG={TAG_OLD}\n"
            f"IMGPROXY_IMAGE={IMGPROXY}\n"
            f"IMGPROXY_IMAGE_ID={IMGPROXY_ID}\n"
            f"BACKUP_DIR={self.backups.as_posix()}\n"
            f"MEDIA_ROOT={self.media.as_posix()}\n"
            f"JWT_KEYS_DIR={self.keys_dir}\n"
            "JWT_KEYS_UID=10002\n"
            "JWT_KEYS_GID=10002\n"
        )
        (root / ".env").write_text(self.env_text, newline="\n")
        (root / "docker-compose.yml").write_text("services: {}\n", newline="\n")  # docker itself is a stub
        self.healthy_setup()

    # ------------------------------------------------------------ rules
    def rule(self, pattern: str, code: int = 0, out: str = "") -> None:
        """First matching rule wins; rules added later are checked FIRST (a test overrides the defaults)"""
        self.count += 1
        name = f"{1000 - self.count:04d}"
        (self.stub / "rules" / name).write_text(f"{pattern}\n{code}\n{out}", newline="\n")

    def healthy_setup(self, tag: str = TAG_NEW) -> None:
        self.rule("version --format*", 0, "27.3.1\n")
        self.rule("compose version --short", 0, "2.29.7\n")
        self.rule("compose --profile tools config --services", 0, "api\nmedia-worker\nimgproxy\nmigrate\ndb-backup\n")
        self.rule("image inspect --format {{.Id}} " + IMGPROXY, 0, IMGPROXY_ID + "\n")
        self.rule("image inspect watch-web:* --format*", 0, "2a8c1e7aaaa 2026-11-24T09:12:00Z\n")
        self.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check check*", 0,
                  "Schema check: database at 037_outbox_events; release x migrates it to 038_x\n")
        # a rollback target (role api) runs on the newer schema without migrating
        self.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check check "
                  "--role api", 0, "Schema check: database at 038_x, newer than this release (037_outbox_events); "
                  "allowed (min code head none); not migrating, not seeding\n")
        self.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check status", 0,
                  "INFO: Loaded configuration for environment: production\ndatabase_revision=037_outbox_events\n"
                  "min_code_head=\ncode_head=037_outbox_events\nversion=" + TAG_OLD + "\n")
        self.rule("compose run --rm -T db-backup create --label pre-upgrade", 0, "20261124T101420Z-pre-upgrade\n")
        self.media_probe("marker")
        self.rule(MEDIA_PROOF, 0, "media root /x: ok\n")
        self.rule(TOKEN_KEYS_GATE + " *", 0, "token_keys_tool=yes\n")
        self.rule(TOKEN_KEYS_CHECK, 0, "")
        self.ps(tag)

    def media_probe(self, state: str, code: int = 0) -> None:
        """What the sh probe inside the release's container answers about MEDIA_ROOT (and how it exits)"""
        self.rule(MEDIA_PROBE + "*", code, state + "\n")

    def ps(self, tag: str, api_health: str = "healthy") -> None:
        self.rule("compose ps *--format*", 0,
                  f"api|watch-web:{tag}|running|{api_health}\nmedia-worker|watch-web:{tag}|running|\n"
                  f"imgproxy|{IMGPROXY}|running|healthy\n")

    # ------------------------------------------------------------ run and look
    def run(self, *args: str, answer: str = "", extra_env=None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.update({"PATH": str(self.bin) + os.pathsep + env.get("PATH", ""), "STUB_DIR": self.stub.as_posix(),
                    "RELEASE_POLL_SECONDS": "0", "RELEASE_WAIT_SECONDS": "2", "RELEASE_MIN_FREE_MB": "1",
                    "USER": "operator"})
        env.pop("WATCH_WEB_TAG", None)
        env.update(extra_env or {})
        return subprocess.run([SH, SCRIPT.as_posix(), *args], cwd=self.root, env=env, input=answer,
                              capture_output=True, text=True, timeout=60)

    def calls(self) -> list[str]:
        path = self.stub / "calls.log"
        return path.read_text().splitlines() if path.exists() else []

    def calls_with_tag(self) -> list[str]:
        path = self.stub / "env.log"
        return path.read_text().splitlines() if path.exists() else []

    def changing_calls(self) -> list[str]:
        changing = ("compose up", "db-backup create", "compose run --rm -T migrate", "image rm", "build ", "load")
        return [call for call in self.calls() if any(word in call for word in changing)]

    @property
    def env(self) -> str:
        return (self.root / ".env").read_text()

    @property
    def history(self) -> str:
        path = self.root / "deploy" / "release-history.log"
        return path.read_text() if path.exists() else ""

    def add_history(self, *lines: str) -> None:
        with open(self.root / "deploy" / "release-history.log", "a", newline="\n") as f:
            for line in lines:
                f.write(line + "\n")


@pytest.fixture
def project(tmp_path) -> Project:
    return Project(tmp_path)


def fix_line(result) -> str:
    lines = [line for line in result.stderr.splitlines() if line.startswith("release.sh: ")]
    assert lines, result.stdout + result.stderr
    return lines[-1]


# ---------------------------------------------------------------- the script itself

def test_the_script_is_ascii_and_parses():
    SCRIPT.read_bytes().decode("ascii")
    assert b"\r" not in SCRIPT.read_bytes(), "LF line ends: the server's sh reads a CR as part of the command"
    assert subprocess.run([SH, "-n", SCRIPT.as_posix()], capture_output=True).returncode == 0


def test_usage_errors_exit_1(project):
    assert project.run().returncode == 1
    assert project.run("frobnicate").returncode == 1
    assert project.run("deploy").returncode == 1


def test_every_exit_code_is_in_the_runbook():
    runbook = (PROJECT_ROOT / "RELEASE.md").read_text(encoding="utf-8")
    for code in range(6):
        assert re.search(rf"^\| *{code} *\|", runbook, re.M), f"exit code {code} missing from RELEASE.md"


# ---------------------------------------------------------------- build

def git_rules(project, dirty: str = "") -> None:
    project.rule("status --porcelain", 0, dirty)
    project.rule("rev-parse HEAD", 0, "2a8c1e7" + "1" * 33 + "\n")
    project.rule("show -s --date=format-local:%Y.%m.%d --format=%cd HEAD", 0, "2026.11.24\n")
    project.rule("show -s --date=format-local:%Y-%m-%dT%H:%M:%SZ --format=%cd HEAD", 0, "2026-11-24T09:12:00Z\n")
    project.rule("image inspect watch-web:*", 1, "")


def test_build_computes_the_tag_from_the_commit(project):
    git_rules(project)
    result = project.run("build")
    assert result.returncode == 0, result.stdout + result.stderr
    builds = [call for call in project.calls() if call.startswith("build ")]
    assert builds == [
        "build --build-arg WATCH_WEB_VERSION=2026.11.24-2a8c1e7 --build-arg WATCH_WEB_REVISION=2a8c1e7"
        + "1" * 33 + " --build-arg WATCH_WEB_CREATED=2026-11-24T09:12:00Z -t watch-web:2026.11.24-2a8c1e7 ."
    ]
    assert "watch-web:2026.11.24-2a8c1e7" in result.stdout
    env_log = project.calls_with_tag()
    assert any(line.startswith("|show -s --date=format-local:%Y.%m.%d") for line in env_log)


def test_build_takes_the_date_in_utc(project):
    git_rules(project)
    project.rule("show -s --date=format-local:%Y.%m.%d --format=%cd HEAD", 0, "2026.11.24\n")
    result = project.run("build", extra_env={"TZ": "Pacific/Kiritimati"})
    assert result.returncode == 0
    script = SCRIPT.read_text(encoding="ascii")
    assert "TZ=UTC git show -s --date=format-local:%Y.%m.%d --format=%cd HEAD" in script


def test_build_refuses_a_dirty_tree(project):
    git_rules(project, dirty=" M app/main.py\n")
    result = project.run("build")
    assert result.returncode == 2
    assert "uncommitted" in fix_line(result) and "Fix:" in fix_line(result)
    assert not [call for call in project.calls() if call.startswith("build ")]


def test_build_skips_an_existing_tag(project):
    git_rules(project)
    project.rule("image inspect watch-web:2026.11.24-2a8c1e7*", 0, "x\n")
    result = project.run("build")
    assert result.returncode == 0
    assert not [call for call in project.calls() if call.startswith("build ")]
    assert "exists" in result.stdout


# ---------------------------------------------------------------- status

def test_status_prints_tag_services_and_schema(project):
    project.ps(TAG_OLD)
    project.add_history(f"2026-11-20T10:00:00Z deploy 2026.11.01-0000000 -> {TAG_OLD} ok backup=x by=a")
    result = project.run("status")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert f"WATCH_WEB_TAG={TAG_OLD}" in out
    assert "api" in out and f"watch-web:{TAG_OLD}" in out and "healthy" in out
    assert "database_revision=037_outbox_events" in out and "code_head=037_outbox_events" in out
    assert "INFO: Loaded configuration" not in out
    assert "imgproxy image id matches" in out
    assert f"-> {TAG_OLD} ok" in out
    assert not project.changing_calls()


# ---------------------------------------------------------------- deploy: checks before any change

def test_deploy_refuses_an_unknown_image(project):
    project.rule(f"image inspect watch-web:{TAG_NEW} --format*", 1, "Error: No such image\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 2
    assert f"watch-web:{TAG_NEW}" in fix_line(result) and "release.sh load" in fix_line(result)
    assert not project.changing_calls() and project.env == project.env_text


def test_deploy_refuses_when_the_schema_check_refuses(project):
    project.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check check*", 3,
                 "SCHEMA CHECK FAILED (migrate): the database is at 040_x, which release y ...\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 3
    assert "SCHEMA CHECK FAILED (migrate)" in result.stdout + result.stderr
    assert not project.changing_calls() and project.env == project.env_text
    assert f"{TAG_NEW}|compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check " \
           "check --role migrate" in project.calls_with_tag(), "the check runs from the NEW image"


def test_deploy_refuses_without_a_backup_service(project):
    project.rule("compose --profile tools config --services", 0, "api\nmedia-worker\nimgproxy\nmigrate\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 2
    assert "--no-backup" in fix_line(result)
    assert not project.changing_calls() and project.env == project.env_text


def test_deploy_without_a_backup_service_and_no_backup(project):
    project.rule("compose --profile tools config --services", 0, "api\nmedia-worker\nimgproxy\nmigrate\n")
    result = project.run("deploy", TAG_NEW, "--yes", "--no-backup")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not [call for call in project.calls() if "db-backup" in call and "create" in call]
    assert "backup=none" in project.history


def test_deploy_refuses_another_imgproxy_image(project):
    project.rule("image inspect --format {{.Id}} " + IMGPROXY, 0, "sha256:" + "cd" * 32 + "\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 2
    assert "IMGPROXY_IMAGE_ID" in fix_line(result)
    assert not project.changing_calls()


def test_deploy_refuses_too_little_free_space(project):
    result = project.run("deploy", TAG_NEW, "--yes", extra_env={"RELEASE_MIN_FREE_MB": "999999999"})
    assert result.returncode == 2
    assert "free" in fix_line(result)
    assert not project.changing_calls()


def test_deploy_refuses_a_failing_compose_config(project):
    project.rule("compose config -q", 1, "required variable WATCH_WEB_TAG is missing a value\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 2
    assert not project.changing_calls()


def test_deploy_dry_run_stops_on_a_failing_token_keys_check(project):
    """The candidate reads the keyring as its api will (user, group_add, mount): an api that would refuse to start is
    never deployed"""
    project.rule(TOKEN_KEYS_CHECK, 2, f"jwt_keys: the keyring directory {project.keys_dir} is missing\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert f"jwt_keys: the keyring directory {project.keys_dir} is missing" in result.stderr
    assert "token keys" in fix_line(result) and "DEPLOYMENT.md" in fix_line(result)
    # .env still names the running release: init must run from the release being deployed (the first upgrade)
    assert f"WATCH_WEB_TAG={TAG_NEW} docker compose run --rm jwt-keys init" in fix_line(result)
    assert f"{TAG_NEW}|{TOKEN_KEYS_CHECK}" in project.calls_with_tag(), "the check runs from the NEW image"
    assert "Dry run: every check passed" not in result.stdout
    assert not project.changing_calls() and project.env == project.env_text


def test_deploy_prints_the_token_keys_line(project):
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"  ok   token keys: {project.keys_dir}\n" in result.stdout


def test_deploy_of_an_image_without_the_token_keys_tool(project):
    """The restore runbook deploys the release that took the backup; one without the tool never reads the keyring"""
    project.rule(TOKEN_KEYS_GATE + " *", 0, "token_keys_tool=no\n")
    project.rule(TOKEN_KEYS_CHECK, 2, "jwt_keys: must not run\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"{TAG_NEW}|{TOKEN_KEYS_GATE}" in "\n".join(project.calls_with_tag()), "asked of the NEW image"
    assert TOKEN_KEYS_CHECK not in project.calls() and "token keys" not in result.stdout


def test_a_token_keys_tool_question_without_an_answer_stops(project):
    project.rule(TOKEN_KEYS_GATE + " *", 125, "Error response from daemon: something\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "token keyring tool" in fix_line(result)
    assert TOKEN_KEYS_CHECK not in project.calls() and not project.changing_calls()


@pytest.mark.parametrize("line", ["", "JWT_KEYS_DIR=\n", "JWT_KEYS_DIR=''\n"])
def test_deploy_refuses_without_jwt_keys_dir_in_env(project, line):
    """Every compose command interpolates ${JWT_KEYS_DIR:?...}: the script names the line before it runs one"""
    text = project.env_text.replace(f"JWT_KEYS_DIR={project.keys_dir}\n", line)
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "JWT_KEYS_DIR" in fix_line(result) and "DEPLOYMENT.md" in fix_line(result)
    assert [call for call in project.calls() if call.startswith("compose")] == ["compose version --short"]
    assert project.env == text


def only_docker_answered(project) -> bool:
    """No compose command ran but `compose version`: nothing created a host directory or changed anything"""
    return [call for call in project.calls() if call.startswith("compose")] == ["compose version --short"]


def test_deploy_refuses_a_missing_keyring_directory(project):
    """compose would not create it (create_host_path: false) and refuses every run without it; a root-owned
    directory Docker made would keep init from writing there"""
    project.keys.rmdir()
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    line = fix_line(result)
    assert project.keys_dir in line and "does not exist" in line and "DEPLOYMENT.md" in line
    assert f"WATCH_WEB_TAG={TAG_NEW} docker compose run --rm jwt-keys init" in line
    assert only_docker_answered(project) and not project.keys.exists()


@pytest.mark.parametrize("keys_line, other_line", [
    ("JWT_KEYS_GID=10002", "MEDIA_GID=10002"),
    ("JWT_KEYS_GID=10002", "PKI_SOCKET_GID=10002"),
    ("JWT_KEYS_GID=10002", "BACKUP_GID=10002"),
    ("JWT_KEYS_UID=10002", "MEDIA_UID=10002"),
    ("JWT_KEYS_UID=10002", "BACKUP_UID=10002"),
    ("JWT_KEYS_UID=10002", "PKI_SIGNER_UID=10002"),
])
def test_deploy_refuses_token_key_ids_shared_with_another_service(project, keys_line, other_line):
    """The key files are 0640 for JWT_KEYS_GID: a group the nginx user, the signer or the backup tool holds would
    read them, an owner they run as could rewrite them"""
    text = project.env_text + other_line + "\n"
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    line = fix_line(result)
    assert keys_line.split("=")[0] in line and other_line.split("=")[0] in line and "DEPLOYMENT.md" in line
    assert only_docker_answered(project) and project.env == text


@pytest.mark.parametrize("name", ["JWT_KEYS_UID", "JWT_KEYS_GID"])
@pytest.mark.parametrize("value", ["0", "00"])
def test_deploy_refuses_root_token_key_ids(project, name, value):
    text = project.env_text.replace(f"{name}=10002\n", f"{name}={value}\n")
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert f"{name}={value}" in fix_line(result) and "root" in fix_line(result)
    assert only_docker_answered(project)


@pytest.mark.parametrize("name", ["JWT_KEYS_UID", "JWT_KEYS_GID"])
@pytest.mark.parametrize("value", ["watch-web-jwt", "CHANGE_ME", "10002 ", "-1"])
def test_deploy_refuses_non_numeric_token_key_ids(project, name, value):
    text = project.env_text.replace(f"{name}=10002\n", f"{name}={value}\n")
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert name in fix_line(result) and "number" in fix_line(result)
    assert only_docker_answered(project)


@pytest.mark.parametrize("keys_line, other_line", [
    ("JWT_KEYS_GID=033", "MEDIA_GID=33"),
    ("JWT_KEYS_UID=10002", "BACKUP_UID=010002"),
])
def test_ids_are_compared_as_numbers(project, keys_line, other_line):
    name = keys_line.split("=")[0]
    text = project.env_text.replace(f"{name}=10002\n", keys_line + "\n") + other_line + "\n"
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert name in fix_line(result) and other_line.split("=")[0] in fix_line(result)
    assert only_docker_answered(project)


@pytest.mark.parametrize("name, other", [("JWT_KEYS_UID", "MEDIA_UID"), ("JWT_KEYS_GID", "MEDIA_GID")])
def test_unset_media_ids_are_compose_default(project, name, other):
    """compose runs the api and the worker as ${MEDIA_UID:-10001}:${MEDIA_GID:-10001}: unset means 10001"""
    text = project.env_text.replace(f"{name}=10002\n", f"{name}=10001\n")
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert name in fix_line(result) and other in fix_line(result) and "10001" in fix_line(result)
    assert only_docker_answered(project)


def test_unset_other_ids_are_no_collision(project):
    """MEDIA_UID / MEDIA_GID unset (10001, not the keyring's 10002) and no PKI or backup ids"""
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr


# ---------------------------------------------------------------- the audit retention ids and directory

def audit_env(project, **changes) -> str:
    """.env with the audit-purge tool service enabled: its directory (made here) and ids of its own"""
    archive = project.root.parent / (project.root.name + "-audit-archive")      # outside the project directory
    archive.mkdir(exist_ok=True)
    values = {"COMPOSE_FILE": "docker-compose.yml:docker-compose.audit.yml", "AUDIT_ARCHIVE_DIR": archive.as_posix(),
              "AUDIT_UID": "10005", "AUDIT_GID": "10005", **changes}
    text = project.env_text + "".join(f"{name}={value}\n" for name, value in values.items() if value is not None)
    (project.root / ".env").write_text(text, newline="\n")
    return text


def test_deploy_passes_with_the_audit_retention_set_up(project):
    audit_env(project)
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("missing", ["AUDIT_ARCHIVE_DIR", "AUDIT_UID", "AUDIT_GID"])
def test_deploy_refuses_a_half_set_audit_retention(project, missing):
    """The override is named, or one of its lines is set: all three are needed (compose would stop on the first)"""
    text = audit_env(project, **{missing: None})
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert missing in fix_line(result) and "Audit retention" in fix_line(result)
    assert only_docker_answered(project) and project.env == text
    # without the override in COMPOSE_FILE too: a line of it is set
    audit_env(project, COMPOSE_FILE=None, **{missing: None})
    assert project.run("deploy", TAG_NEW, "--dry-run").returncode == 2


def test_deploy_refuses_a_missing_audit_archive_directory(project):
    """compose would not create it (create_host_path: false); a root-owned one Docker made could not be written"""
    audit_env(project, AUDIT_ARCHIVE_DIR=(project.root.parent / "nowhere").as_posix())
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "AUDIT_ARCHIVE_DIR" in fix_line(result) and "install -d -m 0700" in fix_line(result)
    assert only_docker_answered(project)


def test_deploy_refuses_an_audit_archive_inside_the_project(project):
    """The project directory is the build context and belongs to the operator: the archive lives outside it"""
    inside = project.root / "audit-archive"
    inside.mkdir()
    # the path as the shell sees the project directory (pwd), whatever form the test's tmp_path has
    pwd = subprocess.run([SH, "-c", "pwd"], cwd=project.root, capture_output=True, text=True).stdout.strip()
    audit_env(project, AUDIT_ARCHIVE_DIR=pwd + "/audit-archive")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "inside the project directory" in fix_line(result)
    assert only_docker_answered(project)


@pytest.mark.parametrize("audit_line, other_line", [
    ("AUDIT_UID", "MEDIA_UID=10005"),
    ("AUDIT_UID", "BACKUP_UID=10005"),
    ("AUDIT_UID", "PKI_SIGNER_UID=10005"),
    ("AUDIT_UID", "JWT_KEYS_UID=010005"),
    ("AUDIT_GID", "MEDIA_GID=10005"),
    ("AUDIT_GID", "PKI_SOCKET_GID=10005"),
    ("AUDIT_GID", "BACKUP_GID=10005"),
    ("AUDIT_GID", "JWT_KEYS_GID=10005"),
])
def test_deploy_refuses_audit_ids_shared_with_another_service(project, audit_line, other_line):
    """The archives are what was removed from the audit log: nothing else runs as their owner or holds their group"""
    text = audit_env(project) + other_line + "\n"
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    line = fix_line(result)
    assert audit_line in line and other_line.split("=")[0] in line and "the audit archive" in line
    assert "watch-web-audit" in line and "Audit retention" in line
    assert only_docker_answered(project) and project.env == text


@pytest.mark.parametrize("name", ["AUDIT_UID", "AUDIT_GID"])
@pytest.mark.parametrize("value, word", [("0", "root"), ("watch-web-audit", "number")])
def test_deploy_refuses_root_and_non_numeric_audit_ids(project, name, value, word):
    audit_env(project, **{name: value})
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert name in fix_line(result) and word in fix_line(result) and "Audit retention" in fix_line(result)
    assert only_docker_answered(project)


def test_unset_media_ids_are_the_compose_default_for_the_audit_ids_too(project):
    audit_env(project, AUDIT_UID="10001")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "AUDIT_UID" in fix_line(result) and "MEDIA_UID" in fix_line(result)


def test_token_key_id_messages_still_name_the_keyring(project):
    text = project.env_text.replace("JWT_KEYS_UID=10002\n", "JWT_KEYS_UID=0\n")
    (project.root / ".env").write_text(text, newline="\n")
    line = fix_line(project.run("deploy", TAG_NEW, "--dry-run"))
    assert "the token keyring would belong to root" in line and "watch-web-jwt" in line and "Token keys" in line


# ---------------------------------------------------------------- deploy: the prompt, dry run, steps

def test_no_at_the_prompt_changes_nothing(project):
    result = project.run("deploy", TAG_NEW, answer="n\n")
    assert result.returncode == 4
    assert "Proceed? [y/N]" in result.stdout
    assert not project.changing_calls() and project.env == project.env_text and project.history == ""


def test_an_empty_answer_is_no(project):
    assert project.run("deploy", TAG_NEW, answer="").returncode == 4
    assert not project.changing_calls()


def test_dry_run_prints_the_plan_and_changes_nothing(project):
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout
    for step in ("1. back up the database", "2. migrate the database", "3. set WATCH_WEB_TAG=" + TAG_NEW,
                 "4. restart", "5. wait"):
        assert step in out, step
    assert "Proceed?" not in out
    assert not project.changing_calls() and project.env == project.env_text and project.history == ""
    assert not (project.root / ".env.bak").exists()


def test_a_successful_deploy(project):
    result = project.run("deploy", TAG_NEW, answer="y\n")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = project.calls_with_tag()
    order = [line for line in calls if any(w in line for w in ("db-backup create", "-T migrate", "compose up -d"))]
    assert order == [
        "|compose run --rm -T db-backup create --label pre-upgrade",
        f"{TAG_NEW}|compose run --rm -T migrate",
        "|compose up -d",
    ], "backup with the running release, migrate with the new one, then the switch"
    assert project.env == project.env_text.replace(f"WATCH_WEB_TAG={TAG_OLD}", f"WATCH_WEB_TAG={TAG_NEW}")
    assert (project.root / ".env.bak").read_text() == project.env_text
    assert not (project.root / ".env.tmp").exists()
    line = project.history.strip()
    assert re.fullmatch(rf"\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ deploy {TAG_OLD} -> {TAG_NEW} ok "
                        r"backup=20261124T101420Z-pre-upgrade by=operator", line), line


def test_deploy_appends_a_missing_tag_line(project):
    text = project.env_text.replace(f"WATCH_WEB_TAG={TAG_OLD}\n", "")
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert project.env == text + f"WATCH_WEB_TAG={TAG_NEW}\n"
    assert f"deploy none -> {TAG_NEW} ok" in project.history


def test_yes_skips_only_the_prompt(project):
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 0
    assert "Proceed?" not in result.stdout
    assert "1. back up the database" in result.stdout


@pytest.mark.parametrize("failing, step", [
    ("compose run --rm -T db-backup create --label pre-upgrade", "backup"),
    ("compose run --rm -T migrate", "migrate"),
])
def test_a_failing_backup_or_migration_leaves_env_alone(project, failing, step):
    project.rule(failing, 1, "failed: something\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 2
    assert project.env == project.env_text
    assert not [call for call in project.calls() if "compose up" in call]
    assert f"failed step={step}" in project.history


def test_not_healthy_in_time_exits_5_with_the_rollback_hint(project):
    project.ps(TAG_NEW, api_health="starting")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 5
    assert "deploy/release.sh rollback" in fix_line(result)
    assert f"WATCH_WEB_TAG={TAG_NEW}" in project.env
    assert "failed step=wait" in project.history


def test_waiting_checks_the_running_image(project):
    project.ps(TAG_OLD)  # healthy, but still the old containers
    assert project.run("deploy", TAG_NEW, "--yes").returncode == 5


# ---------------------------------------------------------------- rollback

def test_rollback_picks_the_previous_tag_from_the_history(project):
    project.add_history(f"2026-11-20T10:00:00Z deploy 2026.11.01-0000000 -> {TAG_OLD} ok backup=a by=x",
                        f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=20261124T1-pre-upgrade by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.ps(TAG_OLD)
    result = project.run("rollback", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"WATCH_WEB_TAG={TAG_OLD}" in project.env
    assert f"{TAG_OLD}|compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check " \
           "check --role api" in project.calls_with_tag()
    assert not [call for call in project.calls() if "db-backup" in call or "-T migrate" in call.split("python")[0]]
    assert f"rollback {TAG_NEW} -> {TAG_OLD} ok" in project.history


def test_rollback_refuses_when_the_old_release_refuses_the_schema(project):
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=20261124T1-pre-upgrade by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check check*", 3,
                 "SCHEMA CHECK FAILED (api): the database is at 039_c ...\n")
    result = project.run("rollback", "--yes")
    assert result.returncode == 3
    line = fix_line(result)
    assert "database restore" in line and "20261124T1-pre-upgrade" in line and "Restore the database" in line
    assert f"WATCH_WEB_TAG={TAG_NEW}" in project.env
    assert not project.changing_calls()


def test_rollback_without_history_refuses(project):
    result = project.run("rollback", "--yes")
    assert result.returncode == 2
    assert "release-history.log" in fix_line(result)


def test_rollback_to_an_image_older_than_the_schema_check(project):
    """The first release with release.sh rolls back to the build before it, which has no schema_check: the script
    compares that image's alembic head with the database revision instead"""
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check check*", 1,
                 "/usr/local/bin/python: No module named app.backend.cli.schema_check\n")
    project.rule("compose run --rm -T --no-deps --entrypoint python migrate -c *", 0, "037_outbox_events\n")
    project.ps(TAG_OLD)
    result = project.run("rollback", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"WATCH_WEB_TAG={TAG_OLD}" in project.env

    project.rule("compose run --rm -T --no-deps --entrypoint python migrate -c *", 0, "036_webm_media_types\n")
    project.add_history(f"2026-11-24T11:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    assert project.run("rollback", "--yes").returncode == 3


def test_rollback_to_an_image_without_the_token_keys_tool(project):
    """A target from before the keyring (2026.12.07-9f83e09) never reads it: no token keys check"""
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.rule(TOKEN_KEYS_GATE + " *", 0, "token_keys_tool=no\n")
    project.rule(TOKEN_KEYS_CHECK, 2, "jwt_keys: must not run\n")
    project.ps(TAG_OLD)
    result = project.run("rollback", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"WATCH_WEB_TAG={TAG_OLD}" in project.env
    assert f"{TAG_OLD}|{TOKEN_KEYS_GATE}" in "\n".join(project.calls_with_tag()), "asked of the TARGET image"
    assert TOKEN_KEYS_CHECK not in project.calls()
    assert "token keys" not in result.stdout


def test_rollback_checks_the_token_keys_of_a_target_with_the_tool(project):
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.rule(TOKEN_KEYS_CHECK, 2, f"jwt_keys: {project.keys_dir} is writable by its group\n")
    result = project.run("rollback", "--yes")
    assert result.returncode == 2, result.stdout + result.stderr
    assert f"jwt_keys: {project.keys_dir} is writable by its group" in result.stderr
    assert f"{TAG_OLD}|{TOKEN_KEYS_CHECK}" in project.calls_with_tag()
    assert f"WATCH_WEB_TAG={TAG_NEW}" in project.env and not project.changing_calls()


def test_rollback_refuses_without_jwt_keys_dir_in_env(project):
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    text = project.env_text.replace(TAG_OLD, TAG_NEW).replace(f"JWT_KEYS_DIR={project.keys_dir}\n", "")
    (project.root / ".env").write_text(text, newline="\n")
    result = project.run("rollback", "--yes")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "JWT_KEYS_DIR" in fix_line(result)
    assert [call for call in project.calls() if call.startswith("compose")] == ["compose version --short"]
    assert project.env == text


def test_rollback_no_at_the_prompt(project):
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    assert project.run("rollback", answer="no\n").returncode == 4
    assert f"WATCH_WEB_TAG={TAG_NEW}" in project.env


# ---------------------------------------------------------------- prune, save, load

def test_prune_keeps_the_newest_the_env_tag_and_the_history(project):
    tags = ["2026.11.26-0000006", "2026.11.25-0000005", "2026.11.24-0000004", "2026.11.23-0000003",
            "2026.11.22-0000002", TAG_OLD, "2026.11.01-0000001", "<none>"]
    project.rule("image ls watch-web --format {{.Tag}}", 0, "\n".join(tags) + "\n")
    project.add_history("2026-11-22T00:00:00Z deploy 2026.11.01-0000001 -> 2026.11.22-0000002 ok backup=a by=x",
                        "2026-11-23T00:00:00Z deploy 2026.11.22-0000002 -> 2026.11.23-0000003 ok backup=a by=x",
                        "2026-11-24T00:00:00Z rollback 2026.11.23-0000003 -> 2026.11.22-0000002 ok by=x")
    result = project.run("prune", "--keep", "3", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    removed = sorted(call.split("watch-web:")[1] for call in project.calls() if call.startswith("image rm"))
    # kept: newest 3 (26, 25, 24), .env (TAG_OLD), the last 3 history lines (01, 22, 23)
    assert removed == [], removed
    project.add_history("2026-11-25T00:00:00Z deploy 2026.11.22-0000002 -> 2026.11.25-0000005 ok backup=a by=x",
                        "2026-11-26T00:00:00Z deploy 2026.11.25-0000005 -> 2026.11.26-0000006 ok backup=a by=x",
                        "2026-11-26T01:00:00Z deploy 2026.11.26-0000006 -> 2026.11.24-0000004 ok backup=a by=x")
    result = project.run("prune", "--keep", "3", "--yes")
    removed = sorted(call.split("watch-web:")[1] for call in project.calls() if call.startswith("image rm"))
    assert removed == ["2026.11.01-0000001", "2026.11.23-0000003"], removed


def test_prune_dry_run_removes_nothing(project):
    project.rule("image ls watch-web --format {{.Tag}}", 0, "a\nb\nc\nd\ne\n")
    result = project.run("prune", "--keep", "1", "--dry-run")
    assert result.returncode == 0
    assert not [call for call in project.calls() if call.startswith("image rm")]
    assert "watch-web:e" in result.stdout


def test_save_writes_the_archive_and_its_checksum(project):
    project.rule(f"save watch-web:{TAG_NEW} {IMGPROXY}", 0, "pretend-image-tar\n")
    result = project.run("save", TAG_NEW, "images.tgz")
    assert result.returncode == 0, result.stdout + result.stderr
    archive = project.root / "images.tgz"
    assert archive.exists() and (project.root / "images.tgz.sha256").exists()
    assert (project.root / "images.tgz.sha256").read_text().split()[1].lstrip("*") == "images.tgz"


def test_load_checks_the_checksum_first(project):
    project.rule(f"save watch-web:{TAG_NEW} {IMGPROXY}", 0, "pretend-image-tar\n")
    assert project.run("save", TAG_NEW, "images.tgz").returncode == 0
    project.rule("load", 0, f"Loaded image: watch-web:{TAG_NEW}\nLoaded image: {IMGPROXY}\n")
    result = project.run("load", "images.tgz")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Loaded image: watch-web:{TAG_NEW}" in result.stdout
    assert "load" in project.calls()

    (project.root / "images.tgz").write_bytes(b"tampered")
    calls_before = len([c for c in project.calls() if c == "load"])
    result = project.run("load", "images.tgz")
    assert result.returncode == 2
    assert "checksum" in fix_line(result)
    assert len([c for c in project.calls() if c == "load"]) == calls_before


def test_load_without_the_checksum_file_refuses(project):
    (project.root / "images.tgz").write_bytes(b"x")
    result = project.run("load", "images.tgz")
    assert result.returncode == 2 and ".sha256" in fix_line(result)


# ---------------------------------------------------------------- final review findings

def test_rollback_after_a_failed_deploy_goes_back(project):
    """Review I1: deploy A -> B failed while waiting (exit 5, .env already says B); the Fix line says rollback"""
    project.add_history(f"2026-11-20T10:00:00Z deploy 2026.11.01-0000000 -> {TAG_OLD} ok backup=a by=x",
                        f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} failed step=wait backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.ps(TAG_OLD)
    result = project.run("rollback", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"WATCH_WEB_TAG={TAG_OLD}" in project.env


def test_rollback_after_a_redeploy_of_the_same_tag(project):
    """Review I1: deploy B again after a fix writes deploy B -> B; rollback still goes to A"""
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} failed step=wait backup=b by=x",
                        f"2026-11-24T11:00:00Z deploy {TAG_NEW} -> {TAG_NEW} ok backup=c by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.ps(TAG_OLD)
    result = project.run("rollback", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"WATCH_WEB_TAG={TAG_OLD}" in project.env


def test_rollback_never_migrates(project):
    """Review M1: after a restore and a deploy of the old release, a rollback to the newer release would migrate the
    database forward at its start; a rollback refuses instead"""
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check check*", 0,
                 "Schema check: database at 037_outbox_events; release x migrates it to 038_x\n")
    result = project.run("rollback", "--yes")
    assert result.returncode == 3
    assert "migrate" in fix_line(result) and f"deploy/release.sh deploy {TAG_OLD}" in fix_line(result)
    assert f"WATCH_WEB_TAG={TAG_NEW}" in project.env


def test_save_refuses_when_docker_save_fails(project):
    """Review I2: a pipeline answers gzip's status; a failed docker save must not leave an archive and checksum"""
    project.rule(f"save watch-web:{TAG_NEW} {IMGPROXY}", 1, "")
    result = project.run("save", TAG_NEW, "images.tgz")
    assert result.returncode == 2
    assert "docker save failed" in fix_line(result)
    assert not (project.root / "images.tgz").exists() and not (project.root / "images.tgz.sha256").exists()


def test_save_refuses_a_missing_imgproxy_image(project):
    project.rule("image inspect " + IMGPROXY, 1, "")
    result = project.run("save", TAG_NEW, "images.tgz")
    assert result.returncode == 2 and "docker pull" in fix_line(result)
    assert not [call for call in project.calls() if call.startswith("save ")]


def test_the_script_is_executable_in_git():
    """Review I3: the files archive (git archive) and a checkout must give an executable script"""
    index = subprocess.run(["git", "ls-files", "-s", "deploy/release.sh"], cwd=PROJECT_ROOT, capture_output=True,
                           text=True).stdout
    assert index.startswith("100755 "), index


def test_the_runbook_reads_the_imgproxy_id_on_its_own():
    """Review M4: on an image store where RepoDigests is empty after docker load, a template that indexes it prints
    nothing, the id included; the id is read alone"""
    for name in ("RELEASE.md", ".env.example"):
        text = (PROJECT_ROOT / name).read_text(encoding="utf-8")
        assert "docker image inspect --format '{{.Id}}' ghcr.io/imgproxy/imgproxy:v3.31.4" in text, name
        assert "{{index .RepoDigests 0}} {{.Id}}" not in text, name


def test_status_explains_an_image_without_the_schema_check(project):
    """Live test 2026-11-27: status on the adopted build before release.sh printed an empty schema part"""
    project.rule("compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check status", 1,
                 "/usr/local/bin/python: No module named app.backend.cli.schema_check\n")
    result = project.run("status")
    assert result.returncode == 0
    assert "predates the schema check" in result.stdout


def test_prune_outside_the_project_directory_refuses(project):
    """Review M8: without .env and the history nothing protects the rollback target"""
    (project.root / "docker-compose.yml").unlink()
    project.rule("image ls watch-web --format {{.Tag}}", 0, "a\nb\nc\nd\ne\n")
    result = project.run("prune", "--keep", "1", "--yes")
    assert result.returncode == 1
    assert not [call for call in project.calls() if call.startswith("image rm")]


# ---------------------------------------------------------------- the media root

def probes(project, tag: str) -> list[str]:
    return [line for line in project.calls_with_tag()
            if line.startswith(f"{tag}|compose run --rm --no-deps -T --name watch-web-media-probe-")]


def proofs(project, tag: str) -> list[str]:
    return [line for line in project.calls_with_tag() if line == f"{tag}|{MEDIA_PROOF}"]


def test_deploy_probes_the_media_root_in_a_container_of_the_target_release(project):
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"ok   media root {project.media.as_posix()}\n" in result.stdout
    assert len(probes(project, TAG_NEW)) == 1, "run with the tag being deployed"
    assert not probes(project, TAG_OLD)
    assert "--entrypoint sh api -c" in probes(project, TAG_NEW)[0], "sh and coreutils only: an old image works"
    assert proofs(project, TAG_NEW) == [], "a marked root needs no proof"


def test_the_probe_is_the_marker_rule_in_plain_sh():
    script = SCRIPT.read_text()
    probe = script[script.index("MEDIA_PROBE='"):script.index("MEDIA_PROBE_SECONDS")]
    for part in ('[ -f "$d/$m" ]', "ls -A", "_tmp", "lost+found", "head -n 1"):
        assert part in probe
    assert "python" not in probe and "trap" in probe, "the probe ends on TERM"


@pytest.mark.parametrize("prepare, answer", [
    ("marker", "marker"), ("data", "data"), ("empty", "empty"), ("only_tmp_hidden", "empty"),
    ("marker_dir", "notfile"), ("missing", "missing")])
def test_the_probe_script_answers_for_each_state(tmp_path, prepare, answer):
    script = SCRIPT.read_text()
    probe = script[script.index("MEDIA_PROBE='") + len("MEDIA_PROBE='"):script.index("'\nMEDIA_PROBE_SECONDS")]
    root = tmp_path / "media"
    if prepare != "missing":
        root.mkdir()
    if prepare == "marker":
        (root / ".watch-web-media-root").write_text("x")
    if prepare == "data":
        (root / "2026").mkdir()
    if prepare == "only_tmp_hidden":
        (root / "_tmp").mkdir()
        (root / "lost+found").mkdir()
        (root / ".watch-web-media-root.tmp-1").write_text("x")
        (root / ".snapshot").mkdir()
    if prepare == "marker_dir":
        (root / ".watch-web-media-root").mkdir()
    done = subprocess.run([SH, "-c", probe, "sh", root.as_posix()], capture_output=True, text=True)
    assert done.stdout.strip() == answer, done.stdout + done.stderr


def test_deploy_proves_files_without_the_marker_with_the_target_image(project):
    project.media_probe("data")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0 and "holds files, no marker yet" in result.stdout
    assert "ok   media root proof" in result.stdout and len(proofs(project, TAG_NEW)) == 1


def test_a_refused_proof_stops_the_deploy_before_the_switch(project):
    project.media_probe("data")
    project.rule(MEDIA_PROOF, 3, "MEDIA ROOT CHECK FAILED (api): /x has files but no marker\n")
    result = project.run("deploy", TAG_NEW, "--yes")
    assert result.returncode == 2 and "does not prove it is the media root" in fix_line(result)
    assert "MEDIA ROOT CHECK FAILED (api)" in result.stderr
    assert project.changing_calls() == [] and f"WATCH_WEB_TAG={TAG_OLD}" in project.env


def test_a_target_image_without_the_proof_mode_skips_it(project):
    project.media_probe("data")
    project.rule(MEDIA_PROOF, 2, "main: error: argument --prove: unrecognized arguments: --prove\n")
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 0 and "proof skipped" in result.stdout


def test_a_hung_probe_container_is_removed(project):
    project.media_probe("", code=124)
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert "did not answer" in fix_line(result)
    names = [line.split("--name ")[1].split(" ")[0] for line in probes(project, TAG_NEW)]
    assert len(names) == 1 and names[0].startswith("watch-web-media-probe-")
    assert f"rm -f {names[0]}" in project.calls(), "a killed timeout leaves the container: docker rm -f"


def test_a_healthy_probe_removes_nothing(project):
    project.run("deploy", TAG_NEW, "--dry-run")
    assert not [call for call in project.calls() if call.startswith("rm -f watch-web-media-probe-")]


def test_the_timeout_kills_after_ten_seconds():
    assert 'limit="timeout -k 10 $MEDIA_PROBE_SECONDS"' in SCRIPT.read_text()


@pytest.mark.parametrize("state, words", [
    ("empty", "empty and has no .watch-web-media-root"),
    ("missing", "does not exist"),
    ("notfile", "not a regular file"),
    ("unreadable", "cannot be read by MEDIA_UID"),
    ("", "gave no answer"),
])
def test_deploy_refuses_an_unmounted_media_root(project, state, words):
    project.media_probe(state)
    result = project.run("deploy", TAG_NEW, "--dry-run")
    fix = fix_line(result)
    assert result.returncode == 2 and words in fix
    assert project.changing_calls() == []
    if state in ("empty", "missing"):
        assert "Mount the media share FIRST" in fix and "init-media-root" in fix


def test_deploy_refuses_a_probe_that_times_out_or_fails(project):
    project.media_probe("", code=124)
    assert "did not answer" in fix_line(project.run("deploy", TAG_NEW, "--dry-run"))
    project.media_probe("", code=1)
    result = project.run("deploy", TAG_NEW, "--dry-run")
    assert result.returncode == 2 and "the media probe in a container" in fix_line(result)
    assert "the media probe in a container" in fix_line(result) and "JWT_KEYS_DIR" in fix_line(result)


def test_deploy_refuses_a_relative_or_unset_media_root(project):
    text = project.env.replace(f"MEDIA_ROOT={project.media.as_posix()}", "MEDIA_ROOT=uploads")
    (project.root / ".env").write_text(text, newline="\n")
    assert "not an absolute path" in fix_line(project.run("deploy", TAG_NEW, "--dry-run"))
    (project.root / ".env").write_text(text.replace("MEDIA_ROOT=uploads\n", ""), newline="\n")
    assert "MEDIA_ROOT is not set" in fix_line(project.run("deploy", TAG_NEW, "--dry-run"))


def rolled_back_from_new(project) -> None:
    project.add_history(f"2026-11-24T10:00:00Z deploy {TAG_OLD} -> {TAG_NEW} ok backup=b by=x")
    (project.root / ".env").write_text(project.env_text.replace(TAG_OLD, TAG_NEW), newline="\n")
    project.ps(TAG_OLD)


def test_rollback_probes_the_media_root_with_the_target_release(project):
    rolled_back_from_new(project)
    result = project.run("rollback", "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"ok   media root {project.media.as_posix()}" in result.stdout
    assert len(probes(project, TAG_OLD)) == 1
    assert proofs(project, TAG_OLD) == [] and proofs(project, TAG_NEW) == []


def test_rollback_skips_the_proof_and_names_what_to_do_on_an_older_image(project):
    rolled_back_from_new(project)
    project.media_probe("data")
    result = project.run("rollback", "--yes")
    assert result.returncode == 0 and "proof skipped on a rollback" in result.stdout
    assert proofs(project, TAG_OLD) == []
    rolled_back_from_new(project)
    project.media_probe("empty")
    fix = fix_line(project.run("rollback", "--yes"))
    assert "An older image has no init-media-root" in fix and "install -m 0640" in fix and "<a newer tag>" in fix


def test_rollback_refuses_an_unmounted_media_root_before_any_change(project):
    rolled_back_from_new(project)
    project.media_probe("empty")
    result = project.run("rollback", "--yes")
    assert result.returncode == 2 and "empty and has no .watch-web-media-root" in fix_line(result)
    assert project.changing_calls() == []


# ---------------------------------------------------------------- the installed nginx files

NGINX_FILES = {"nginx-http.conf": "RELEASE_NGINX_HTTP", "nginx-app.conf": "RELEASE_NGINX_APP",
               "nginx-proxy.conf": "RELEASE_NGINX_PROXY"}


def install_nginx_files(project, differ=(), missing=()):
    """The repository copies in the project directory and the installed copies; `differ` names files whose installed
    copy has one byte more, `missing` files that are not installed. Returns the environment for run()"""
    env = {}
    installed = project.root / "installed"
    installed.mkdir()
    for name, variable in NGINX_FILES.items():
        text = f"# {name}\nlocation / {{ }}\n"
        (project.root / name).write_bytes(text.encode())
        env[variable] = (installed / name).as_posix()
        if name in missing:
            continue
        (installed / name).write_bytes(text.encode() + (b"#" if name in differ else b""))
    return env


def test_status_says_nginx_files_match(project):
    env = install_nginx_files(project)
    result = project.run("status", extra_env=env)
    assert result.returncode == 0, result.stderr
    assert "ok   nginx files match the repository copy" in result.stdout
    assert "WARNING" not in result.stdout


HOST_LINES = {
    "nginx-app.conf": ["client_max_body_size 11G;", "    client_body_temp_path /var/www/nginx_uploads 1 2;",
                       "    alias /var/www/radio_monitoring/uploads/;", "    root /var/www/radio_monitoring/uploads;"],
    "nginx-http.conf": ["proxy_cache_path /var/cache/nginx/thumbs levels=1:2 keys_zone=thumbs:64m max_size=20g;",
                        "    server 127.0.0.1:8000;         # API_PORT in .env"],
}
HOST_EDITS = [("11G", "50G"), ("/var/www/nginx_uploads", "/srv/up"), ("/var/www/radio_monitoring/uploads", "/mnt/media"),
              ("max_size=20g", "max_size=2g"), ("127.0.0.1:8000", "127.0.0.1:9000")]


def write_host_copies(project, env, edits):
    """The repository copies carry the per-host lines; the installed ones have them edited (edits on app and http)"""
    for name, lines in HOST_LINES.items():
        text = (project.root / name).read_text() + "\n".join(lines) + "\n"
        (project.root / name).write_text(text)
        installed = text
        for old, new in edits:
            installed = installed.replace(old, new)
        Path(env[NGINX_FILES[name]]).write_text(installed)


def test_the_per_host_values_of_deployment_md_do_not_count_as_a_difference(project):
    env = install_nginx_files(project)
    write_host_copies(project, env, HOST_EDITS)
    result = project.run("status", "--strict", extra_env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok   nginx files match the repository copy" in result.stdout and "WARNING" not in result.stdout


def test_another_change_next_to_the_host_values_still_warns(project):
    env = install_nginx_files(project)
    write_host_copies(project, env, HOST_EDITS)
    installed = Path(env["RELEASE_NGINX_APP"])
    installed.write_text(installed.read_text() + "location /new { }\n")
    result = project.run("status", extra_env=env)
    assert "WARNING nginx: " in result.stdout and "nginx-app.conf differs" in result.stdout
    assert project.run("status", "--strict", extra_env=env).returncode == 2


def test_nginx_proxy_conf_is_compared_byte_for_byte_even_on_a_host_line(project):
    env = install_nginx_files(project)
    for path in (project.root / "nginx-proxy.conf", Path(env["RELEASE_NGINX_PROXY"])):
        path.write_text(path.read_text() + "    server 127.0.0.1:8000;\n", newline="")
    Path(env["RELEASE_NGINX_PROXY"]).write_text(Path(env["RELEASE_NGINX_PROXY"]).read_text().replace("8000", "9000"))
    result = project.run("status", extra_env=env)
    assert "WARNING nginx: " in result.stdout and "nginx-proxy.conf differs" in result.stdout


def test_status_warns_with_the_diff_and_still_succeeds(project):
    env = install_nginx_files(project, differ=["nginx-app.conf"])
    result = project.run("status", extra_env=env)
    assert result.returncode == 0, result.stderr
    assert "WARNING nginx: " in result.stdout and "nginx-app.conf" in result.stdout
    assert "nginx-http.conf differs" not in result.stdout and "nginx-proxy.conf differs" not in result.stdout
    if shutil.which("diff"):
        assert "+# nginx-app.conf" not in result.stdout and "-#" in result.stdout or "+#" in result.stdout


def test_a_crlf_installed_copy_is_a_difference(project):
    env = install_nginx_files(project)
    path = Path(env["RELEASE_NGINX_PROXY"])
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    result = project.run("status", extra_env=env)
    assert "WARNING nginx: " in result.stdout and "nginx-proxy.conf" in result.stdout


def test_a_file_that_is_not_installed_is_a_warning(project):
    env = install_nginx_files(project, missing=["nginx-http.conf"])
    result = project.run("status", extra_env=env)
    assert "WARNING nginx: nginx-http.conf is not installed at" in result.stdout


def test_status_strict_refuses_a_difference(project):
    env = install_nginx_files(project, differ=["nginx-http.conf"])
    result = project.run("status", "--strict", extra_env=env)
    assert result.returncode == 2
    assert "--strict" in fix_line(result) and "DEPLOYMENT.md" in fix_line(result)


def test_deploy_warns_and_goes_on_without_strict(project):
    env = install_nginx_files(project, differ=["nginx-app.conf"])
    result = project.run("deploy", TAG_NEW, "--dry-run", extra_env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "WARNING nginx: " in result.stdout and "Dry run: every check passed" in result.stdout


def test_deploy_strict_refuses_before_anything_changes(project):
    env = install_nginx_files(project, differ=["nginx-app.conf"])
    result = project.run("deploy", TAG_NEW, "--yes", "--strict", extra_env=env)
    assert result.returncode == 2
    assert "differs from the repository copy" in fix_line(result)
    assert not project.changing_calls() and project.env == project.env_text


def test_deploy_strict_passes_when_the_files_match(project):
    env = install_nginx_files(project)
    result = project.run("deploy", TAG_NEW, "--dry-run", "--strict", extra_env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok   nginx files match the repository copy" in result.stdout


def test_without_repository_copies_nothing_is_compared(project):
    result = project.run("status")
    assert "WARNING nginx" not in result.stdout
