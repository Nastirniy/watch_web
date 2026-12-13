"""The services never start on an empty or unmounted media directory (bootstrap/media_root.py, owner 2026-12-13)"""
import errno
import json
import os
import re

import pytest
import yaml
from loguru import logger

from app.backend.bootstrap import media_root
from app.backend.bootstrap.media_root import (
    MARKER_NAME,
    MediaRootError,
    MediaRootState,
    check_media_root,
    enforce_media_root,
    inspect_media_root,
)
from app.backend.cli import media_tools
from app.backend.config import settings
from app.backend.enums.general import AppEnvironment
from tests.paths import PROJECT_ROOT


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.PRODUCTION.value)


@pytest.fixture
def root(tmp_path, monkeypatch):
    path = tmp_path / "media"
    path.mkdir()
    monkeypatch.setattr(settings.storage, "upload_path", path.as_posix())
    return path


@pytest.fixture
def warnings():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record["message"]), level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


def refused(role: str = "api") -> str:
    with pytest.raises(MediaRootError) as error:
        check_media_root(settings, role)
    return str(error.value)


# ---------------------------------------------------------------- the rule

def test_a_relative_path_is_not_configured(production, monkeypatch):
    monkeypatch.setattr(settings.storage, "upload_path", "uploads")
    line = refused()
    assert line.startswith("MEDIA ROOT CHECK FAILED (api): ") and "not an absolute path" in line
    assert inspect_media_root("").state is MediaRootState.NOT_ABSOLUTE


def test_a_missing_directory_is_refused_and_never_created(production, tmp_path, monkeypatch):
    gone = tmp_path / "share"
    monkeypatch.setattr(settings.storage, "upload_path", gone.as_posix())
    assert "does not exist" in refused("worker") and not gone.exists()


def test_a_file_is_not_a_directory(production, tmp_path, monkeypatch):
    file = tmp_path / "file"
    file.write_text("x")
    monkeypatch.setattr(settings.storage, "upload_path", file.as_posix())
    assert "is not a directory" in refused()


def test_an_empty_directory_without_the_marker_is_refused(production, root):
    line = refused("worker")
    assert line.startswith("MEDIA ROOT CHECK FAILED (worker): ") and "probably not mounted" in line
    assert "init-media-root" in line and not (root / MARKER_NAME).exists()


def test_only_tmp_and_lost_and_found_are_not_data(production, root):
    (root / "_tmp").mkdir()
    (root / "lost+found").mkdir()
    assert "probably not mounted" in refused() and not (root / MARKER_NAME).exists()
    assert inspect_media_root(root.as_posix()).state is MediaRootState.EMPTY


def test_the_marker_lets_an_empty_directory_start(production, root, warnings):
    (root / MARKER_NAME).write_text("x")
    status = check_media_root(settings, "api")
    assert status is not None and status.state is MediaRootState.MARKED and warnings == []


def test_a_directory_with_files_and_no_marker_gets_it_written(production, root, warnings):
    (root / "2026").mkdir()
    status = check_media_root(settings, "api")
    assert status is not None and status.state is MediaRootState.MARKED
    assert (root / MARKER_NAME).read_text(encoding="utf-8") == media_root.MARKER_TEXT
    assert [name for name in os.listdir(root) if ".tmp-" in name] == [], "the temp file is renamed away"
    assert len(warnings) == 1 and MARKER_NAME in warnings[0]
    check_media_root(settings, "api")
    assert len(warnings) == 1, "the second start finds the marker and says nothing"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_the_marker_is_written_0640(production, root):
    (root / "_derived").mkdir()
    check_media_root(settings, "api")
    assert (root / MARKER_NAME).stat().st_mode & 0o777 == 0o640


def test_a_directory_that_cannot_be_listed_is_refused_with_the_errno_name(production, root, monkeypatch):
    def broken(path):
        raise OSError(errno.EIO, "I/O error: secret path text")
    monkeypatch.setattr(media_root.os, "scandir", broken)
    line = refused()
    assert "EIO" in line and "secret path text" not in line


def test_a_marker_that_cannot_be_written_is_refused(production, root, monkeypatch):
    (root / "_derived").mkdir()

    def broken(*args, **kwargs):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(media_root, "write_marker", broken)
    assert "cannot be written" in refused() and "EACCES" in refused()


def test_a_failed_marker_write_leaves_no_temp_file(root, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError(5, "io")
    monkeypatch.setattr(media_root.os, "replace", broken)
    with pytest.raises(OSError):
        media_root.write_marker(root)
    assert os.listdir(root) == []


def test_development_keeps_its_behaviour(root, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.DEVELOPMENT.value)
    assert check_media_root(settings, "api") is None
    monkeypatch.setattr(settings.storage, "upload_path", "uploads")
    assert check_media_root(settings, "api") is None


# ---------------------------------------------------------------- the commands

def test_init_media_root_writes_the_marker_and_is_idempotent(root, capsys):
    assert media_tools.main(["init-media-root"]) == 0
    assert (root / MARKER_NAME).is_file() and "wrote" in capsys.readouterr().out
    assert media_tools.main(["init-media-root"]) == 0
    assert "already has" in capsys.readouterr().out


def test_init_media_root_refuses_a_missing_directory(tmp_path, monkeypatch, capsys):
    gone = tmp_path / "share"
    monkeypatch.setattr(settings.storage, "upload_path", gone.as_posix())
    assert media_tools.main(["init-media-root"]) == 3
    assert "MEDIA ROOT CHECK FAILED" in capsys.readouterr().out and not gone.exists()
    monkeypatch.setattr(settings.storage, "upload_path", "uploads")
    assert media_tools.main(["init-media-root"]) == 3


def test_check_media_root_exits_0_or_3(root, capsys):
    assert media_tools.main(["check-media-root"]) == 3
    assert "MEDIA ROOT CHECK FAILED (api)" in capsys.readouterr().out
    (root / "a").mkdir()
    assert media_tools.main(["check-media-root"]) == 0 and (root / MARKER_NAME).exists()


def test_check_media_root_if_production_skips_other_environments(root, monkeypatch):
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.DEVELOPMENT.value)
    assert media_tools.main(["check-media-root", "--if-production"]) == 0
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.PRODUCTION.value)
    assert media_tools.main(["check-media-root", "--if-production"]) == 3


def test_the_worker_exits_3_on_an_unmounted_share(production, root):
    from app.backend.workers import media_worker
    assert media_worker.check_media_root_or_exit() == 3
    (root / MARKER_NAME).write_text("x")
    assert media_worker.check_media_root_or_exit() is None


def test_enforce_names_the_role():
    with pytest.raises(MediaRootError, match=r"^MEDIA ROOT CHECK FAILED \(worker\)"):
        enforce_media_root("relative", "worker")


# ---------------------------------------------------------------- deployment files

def test_compose_never_creates_the_media_root():
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for name, read_only in (("api", False), ("media-worker", False), ("imgproxy", True)):
        mounts = [volume for volume in compose["services"][name]["volumes"] if "MEDIA_ROOT" in str(volume)]
        expected = {"type": "bind", "source": "${MEDIA_ROOT}", "target": "${MEDIA_ROOT}",
                    "bind": {"create_host_path": False}}
        if read_only:
            expected["read_only"] = True
        assert mounts == [expected], name


def test_the_api_image_checks_the_media_root_before_uvicorn():
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = json.loads(re.search(r"^CMD (\[.*\])$", dockerfile, re.M).group(1))[2]
    assert "python -m app.backend.cli.media_tools check-media-root --if-production & " in cmd
    assert cmd.index("check-media-root") < cmd.index("exec python -m uvicorn ")


def test_the_lifespan_checks_the_media_root():
    source = (PROJECT_ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert 'check_media_root(settings, "api")' in source
