"""The services never start on an empty or unmounted media directory (bootstrap/media_root.py, owner 2026-12-13)"""
import errno
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
    require_media_root,
    verify_media_root,
)
from app.backend.cli import media_tools
from app.backend.config import settings
from app.backend.enums.general import AppEnvironment
from app.backend.models.media import MediaFile
from app.backend.models.user_guide import UserGuide, UserGuideFile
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
def database(session_maker, monkeypatch):
    """The test database as the engine of the check (the real one is built from the settings)"""
    async def maker():
        return session_maker
    monkeypatch.setattr(media_root, "_default_session_maker", maker)

    async def no_close():
        return None
    monkeypatch.setattr("app.backend.database.close_db", no_close)
    return session_maker


@pytest.fixture
def warnings():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record["message"]), level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


async def add_media(maker, root: Path, count: int, present: int | None = None, archived: bool = False,
                    age: timedelta = timedelta(hours=1)) -> None:
    """count media rows (ids 1..count); the files of the newest `present` of them are on disk (all by default)"""
    present = count if present is None else present
    async with maker() as session:
        for n in range(1, count + 1):
            rel = f"2026/12/13/obs_001/{n}_x.jpg"
            session.add(MediaFile(id=n, original_filename=f"f{n}.jpg", stored_filename=f"{n}_x.jpg", file_path=rel,
                                  mime_type="image/jpeg", file_extension="jpg", media_type="image",
                                  file_hash=f"{n:064d}", file_size=1, is_deleted=archived,
                                  uploaded_at=datetime.now(timezone.utc) - age))
            if n > count - present:
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(b"x")
        await session.commit()


async def refused(role: str = "api", adopt: bool = True) -> str:
    with pytest.raises(MediaRootError) as error:
        await check_media_root(settings, role, adopt=adopt)
    return str(error.value)


# ---------------------------------------------------------------- the rule without the database

async def test_a_relative_path_is_not_configured(production, monkeypatch):
    monkeypatch.setattr(settings.storage, "upload_path", "uploads")
    line = await refused()
    assert line.startswith("MEDIA ROOT CHECK FAILED (api): ") and "not an absolute path" in line
    assert inspect_media_root("").state is MediaRootState.NOT_ABSOLUTE


async def test_a_missing_directory_is_refused_and_never_created(production, tmp_path, monkeypatch):
    gone = tmp_path / "share"
    monkeypatch.setattr(settings.storage, "upload_path", gone.as_posix())
    line = await refused("worker")
    assert "does not exist" in line and not gone.exists() and "Mount the media share FIRST" in line


async def test_a_file_is_not_a_directory(production, tmp_path, monkeypatch):
    file = tmp_path / "file"
    file.write_text("x")
    monkeypatch.setattr(settings.storage, "upload_path", file.as_posix())
    assert "is not a directory" in await refused()


async def test_an_empty_directory_without_the_marker_is_refused(production, root):
    line = await refused("worker")
    assert line.startswith("MEDIA ROOT CHECK FAILED (worker): ") and "probably not mounted" in line
    assert "Mount the media share FIRST" in line and "new install with an empty database" in line
    assert not (root / MARKER_NAME).exists()


async def test_tmp_lost_and_found_and_hidden_entries_are_not_data(production, root):
    (root / "_tmp").mkdir()
    (root / "lost+found").mkdir()
    (root / f"{MARKER_NAME}.tmp-1-ab").write_text("x")     # the leftover of an interrupted marker write
    (root / ".snapshot").mkdir()
    assert "probably not mounted" in await refused() and not (root / MARKER_NAME).exists()
    assert inspect_media_root(root.as_posix()).state is MediaRootState.EMPTY


async def test_the_marker_lets_an_empty_directory_start_without_the_database(production, root, warnings):
    (root / MARKER_NAME).write_text("x")
    status = await check_media_root(settings, "api")     # no database fixture: it is not asked
    assert status is not None and status.state is MediaRootState.MARKED and warnings == []


async def test_a_directory_named_like_the_marker_is_refused(production, root):
    (root / MARKER_NAME).mkdir()
    assert "not a regular file" in await refused()
    assert media_root.has_marker(root.as_posix()) is False


async def test_a_directory_that_cannot_be_listed_is_refused_with_the_errno_name(production, root, monkeypatch):
    def broken(path):
        raise OSError(errno.EIO, "I/O error: secret path text")
    monkeypatch.setattr(media_root.os, "scandir", broken)
    line = await refused()
    assert "EIO" in line and "secret path text" not in line


async def test_a_hung_mount_is_refused_not_waited_for(production, root, monkeypatch):
    monkeypatch.setattr(media_root, "DEADLINE_SECONDS", 0.2)
    monkeypatch.setattr(media_root, "_inspect", lambda path: time.sleep(5))
    started = time.monotonic()
    line = await refused()
    assert "did not answer" in line and time.monotonic() - started < 3


def test_the_failed_marker_write_leaves_no_temp_file(root, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError(5, "io")
    monkeypatch.setattr(media_root.os, "replace", broken)
    with pytest.raises(OSError):
        media_root.write_marker(root)
    assert os.listdir(root) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_the_marker_is_written_0640(root):
    media_root.write_marker(root)
    assert (root / MARKER_NAME).stat().st_mode & 0o777 == 0o640


async def test_development_keeps_its_behaviour(root, monkeypatch):
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.DEVELOPMENT.value)
    assert await check_media_root(settings, "api") is None
    assert require_media_root(settings, "probe-missing") is None
    monkeypatch.setattr(settings.storage, "upload_path", "uploads")
    assert await check_media_root(settings, "api") is None


# ---------------------------------------------------------------- adoption: the database proves the folder

async def test_files_that_the_newest_rows_name_are_adopted(production, root, database, warnings):
    await add_media(database, root, 8)
    status = await check_media_root(settings, "api")
    assert status is not None and status.state is MediaRootState.MARKED
    assert (root / MARKER_NAME).read_text(encoding="utf-8") == media_root.MARKER_TEXT
    assert [name for name in os.listdir(root) if ".tmp-" in name] == [], "the temp file is renamed away"
    assert len(warnings) == 1 and MARKER_NAME in warnings[0]
    await check_media_root(settings, "api")
    assert len(warnings) == 1, "the second start finds the marker and says nothing"


async def test_only_the_newest_rows_are_looked_up(production, root, database):
    """Old files may be gone: the five newest rows of the kind are the sample"""
    await add_media(database, root, 8, present=5)
    assert await check_media_root(settings, "api") is not None


async def test_an_upload_cut_short_does_not_stop_the_adoption(production, root, database):
    """The row is committed before the file is moved: a deploy that stopped the copy leaves the newest row without
    its file; more files there than missing still proves the folder"""
    await add_media(database, root, 5)
    (root / "2026/12/13/obs_001/5_x.jpg").unlink()
    assert await check_media_root(settings, "api") is not None and (root / MARKER_NAME).is_file()


async def test_more_missing_than_present_is_not_proof(production, root, database):
    await add_media(database, root, 5)
    for n in (3, 4, 5):
        (root / f"2026/12/13/obs_001/{n}_x.jpg").unlink()
    line = await refused()
    assert "only 2 of the newest 5" in line and "3 do not" in line and not (root / MARKER_NAME).exists()


async def test_one_present_and_one_missing_is_not_proof(production, root, database):
    await add_media(database, root, 2)
    (root / "2026/12/13/obs_001/2_x.jpg").unlink()
    assert "only 1 of the newest 2" in await refused()


async def test_young_rows_are_left_out(production, root, database):
    """A row of the last minutes may have no file yet (the copy to a share takes minutes)"""
    await add_media(database, root, 3, present=0, age=timedelta(minutes=2))
    (root / "leftover").mkdir()
    assert "no live media_files" in await refused()
    async with database() as session:
        from sqlmodel import select
        for row in (await session.exec(select(MediaFile))).all():
            row.uploaded_at = datetime.now(timezone.utc) - timedelta(minutes=30)
            session.add(row)
        await session.commit()
    assert "only 0 of the newest 3" in await refused()


def test_a_permission_problem_is_not_a_missing_file(tmp_path, monkeypatch):
    from app.backend.services.backups import reconcile
    original = Path.stat

    def stat(self, *args, **kwargs):
        if self.name == "secret.jpg":
            raise PermissionError(errno.EACCES, "denied")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", stat)
    assert reconcile.file_state(tmp_path / "secret.jpg") == reconcile.FILE_DENIED
    assert reconcile.file_state(tmp_path / "other.jpg") == reconcile.FILE_MISSING
    proof = reconcile.proof_of(tmp_path, [(1, "secret.jpg", "secret.jpg")], [])
    assert proof.denied == 1 and proof.missing == 1 and not proof.proven
    line = media_root.unproven("api", tmp_path.as_posix(), proof)
    assert "could not be read" in line and "permission problem" in line


async def test_the_proof_of_a_hung_mount_returns_within_the_deadline(production, root, database, monkeypatch):
    await add_media(database, root, 3)
    monkeypatch.setattr(media_root, "DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(media_root, "proof_of", lambda *args: time.sleep(5))
    started = time.monotonic()
    assert "did not answer" in await refused()
    assert time.monotonic() - started < 3, "no executor thread is waited for (it would be joined at exit)"


async def test_the_marker_write_on_a_hung_mount_returns_within_the_deadline(production, root, database, monkeypatch):
    await add_media(database, root, 3)
    monkeypatch.setattr(media_root, "DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(media_root, "write_marker", lambda path: time.sleep(5))
    started = time.monotonic()
    assert "did not answer" in await refused()
    assert time.monotonic() - started < 3


def test_a_hung_call_does_not_keep_the_process_alive():
    """The thread left behind is a daemon: the interpreter exits without joining it"""
    import subprocess
    import sys
    code = ("import time\nfrom app.backend.bootstrap.media_root import with_deadline\n"
            "print(with_deadline(lambda: time.sleep(60), 0.2))")
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(PROJECT_ROOT),
                          timeout=40)
    assert done.stdout.strip().endswith("None") and time.monotonic() - started < 30


async def test_guide_files_prove_the_root_too(production, root, database):
    async with database() as session:
        session.add(UserGuide(id=1, title="Guide"))
        session.add(UserGuideFile(id=3, guide_id=1, file_name="a.pdf", stored_name="a.pdf",
                                  file_path="_guides/1/3/a.pdf", content_type="application/pdf", format_id=1,
                                  size_bytes=1, sha256="0" * 64,
                                  created_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await session.commit()
    (root / "_guides/1/3").mkdir(parents=True)
    (root / "_guides/1/3/a.pdf").write_bytes(b"x")
    assert await check_media_root(settings, "worker") is not None and (root / MARKER_NAME).is_file()


async def test_data_without_proving_rows_is_refused(production, root, database):
    (root / "2026").mkdir()
    line = await refused()
    assert "no live media_files or user_guide_files rows" in line and "mount it first" in line
    assert not (root / MARKER_NAME).exists()


async def test_rows_whose_files_are_absent_are_refused(production, root, database):
    await add_media(database, root, 3, present=0)
    (root / "leftover").mkdir()
    line = await refused()
    assert "only 0 of the newest 3" in line and "mount it first" in line and not (root / MARKER_NAME).exists()


async def test_archived_rows_prove_nothing(production, root, database):
    await add_media(database, root, 3, archived=True)
    assert "no live media_files" in await refused()


async def test_a_database_without_tables_has_no_rows(production, root, tmp_path, monkeypatch):
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlmodel.ext.asyncio.session import AsyncSession
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'empty.db').as_posix()}")
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def provide():
        return maker
    monkeypatch.setattr(media_root, "_default_session_maker", provide)
    (root / "2026").mkdir()
    assert "no live media_files" in await refused()
    await engine.dispose()
    assert sa  # imported for the engine above


async def test_an_unreadable_database_refuses(production, root, monkeypatch):
    from sqlalchemy.exc import OperationalError

    async def broken():
        raise OperationalError("select", {}, Exception("secret host text"))
    monkeypatch.setattr(media_root, "_default_session_maker", broken)
    (root / "2026").mkdir()
    line = await refused()
    assert "database cannot be read" in line and "secret host text" not in line


async def test_a_marker_that_cannot_be_written_is_refused(production, root, database, monkeypatch):
    await add_media(database, root, 2)

    def broken(*args, **kwargs):
        raise PermissionError(errno.EACCES, "denied")
    monkeypatch.setattr(media_root, "write_marker", broken)
    assert "EACCES" in await refused()


async def test_without_adopt_an_unmarked_folder_is_refused_and_unchanged(production, root, database):
    await add_media(database, root, 3)
    line = await refused(adopt=False)
    assert "no database check was asked to adopt it" in line and not (root / MARKER_NAME).exists()


def test_verify_never_writes_or_adopts(production, root):
    (root / "2026").mkdir()
    with pytest.raises(MediaRootError):
        verify_media_root(root.as_posix(), "probe-missing")
    with pytest.raises(MediaRootError):
        require_media_root(settings, "probe-missing")
    assert not (root / MARKER_NAME).exists()
    (root / MARKER_NAME).write_text("x")
    assert require_media_root(settings, "probe-missing") is not None


async def test_the_worker_exits_3_on_an_unmounted_share(production, root):
    from app.backend.workers import media_worker
    assert await media_worker.check_media_root_or_exit() == 3
    (root / MARKER_NAME).write_text("x")
    assert await media_worker.check_media_root_or_exit() is None


async def test_enforce_names_the_role():
    with pytest.raises(MediaRootError, match=r"^MEDIA ROOT CHECK FAILED \(worker\)"):
        await enforce_media_root("relative", "worker", adopt=True)


# ---------------------------------------------------------------- the commands

def run(*args: str) -> int:
    return media_tools.main(list(args))


def test_init_media_root_marks_an_empty_folder_of_a_new_install(root, database, capsys):
    assert run("init-media-root") == 0
    assert (root / MARKER_NAME).is_file() and "wrote" in capsys.readouterr().out
    assert run("init-media-root") == 0 and "already has" in capsys.readouterr().out


def test_init_media_root_with_files_and_no_rows_is_a_new_install_too(root, database):
    (root / "2026").mkdir()
    assert run("init-media-root") == 0 and (root / MARKER_NAME).is_file()


def test_init_media_root_refuses_an_empty_mount_point_of_an_install_with_rows(root, database, capsys):
    import asyncio
    asyncio.run(add_media(database, root, 4, present=0))
    assert run("init-media-root") == 3
    out = capsys.readouterr().out
    assert "only 0 of the newest 4" in out and "Mount the media share FIRST" in out and "--force" in out
    assert not (root / MARKER_NAME).exists()
    assert run("init-media-root", "--force") == 0 and (root / MARKER_NAME).is_file()


def test_init_media_root_accepts_a_folder_the_rows_name(root, database):
    import asyncio
    asyncio.run(add_media(database, root, 4))
    assert run("init-media-root") == 0


def test_init_media_root_refuses_a_missing_directory(tmp_path, monkeypatch, capsys):
    gone = tmp_path / "share"
    monkeypatch.setattr(settings.storage, "upload_path", gone.as_posix())
    assert run("init-media-root") == 3
    assert "MEDIA ROOT CHECK FAILED" in capsys.readouterr().out and not gone.exists()
    monkeypatch.setattr(settings.storage, "upload_path", "uploads")
    assert run("init-media-root") == 3


def test_check_media_root_writes_nothing(root, database, capsys):
    import asyncio
    assert run("check-media-root") == 3
    asyncio.run(add_media(database, root, 3))
    assert run("check-media-root") == 3, "an unmarked folder is refused without --adopt"
    assert not (root / MARKER_NAME).exists()
    assert run("check-media-root", "--adopt") == 0 and (root / MARKER_NAME).is_file()
    assert run("check-media-root") == 0
    assert "MEDIA ROOT CHECK FAILED (api)" in capsys.readouterr().out


def test_check_media_root_prove_writes_nothing(root, database, capsys):
    import asyncio
    (root / "2026").mkdir()
    assert run("check-media-root", "--prove") == 3, "files and no rows: not proven"
    asyncio.run(add_media(database, root, 3))
    assert run("check-media-root", "--prove") == 0
    assert not (root / MARKER_NAME).exists()
    assert "MEDIA ROOT CHECK FAILED (api)" in capsys.readouterr().out
    (root / MARKER_NAME).write_text("x")
    assert run("check-media-root", "--prove") == 0


def test_check_media_root_prove_and_adopt_exclude_each_other(root):
    with pytest.raises(SystemExit):
        run("check-media-root", "--prove", "--adopt")


def test_check_media_root_if_production_skips_other_environments(root, monkeypatch):
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.DEVELOPMENT.value)
    assert run("check-media-root", "--if-production") == 0
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.PRODUCTION.value)
    assert run("check-media-root", "--if-production") == 3


@pytest.mark.parametrize("command", ["cleanup-legacy-thumbnails", "reconcile-posters", "reconcile-storyboards",
                                     "probe-missing", "expire-uploads"])
def test_maintenance_commands_refuse_an_unmarked_root_in_production(command, production, root, capsys):
    (root / "2026").mkdir()
    assert run(command) == 3
    assert f"MEDIA ROOT CHECK FAILED ({command})" in capsys.readouterr().out
    assert not (root / MARKER_NAME).exists(), "never adopted"


def test_cleanup_goes_on_with_the_marker_and_in_development(root, monkeypatch):
    assert media_tools.NEEDS_MEDIA_ROOT == {"cleanup-legacy-thumbnails", "reconcile-posters",
                                            "reconcile-storyboards", "probe-missing", "expire-uploads"}
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.DEVELOPMENT.value)
    assert run("cleanup-legacy-thumbnails", "--dry-run") == 0
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.PRODUCTION.value)
    assert run("cleanup-legacy-thumbnails", "--dry-run") == 3
    (root / MARKER_NAME).write_text("x")
    assert run("cleanup-legacy-thumbnails", "--dry-run") == 0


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
    assert "python -m app.backend.cli.media_tools check-media-root --if-production --adopt & " in cmd
    assert cmd.index("check-media-root") < cmd.index("exec python -m uvicorn ")


def test_the_lifespan_checks_the_media_root():
    source = (PROJECT_ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert 'await check_media_root(settings, "api")' in source
