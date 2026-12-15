"""restore_reconcile --apply runs once at a time: a lock file at the media root, refused at once while it is held"""
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.backend.cli.restore_reconcile import LOCK_NAME, REFUSED, run
from app.backend.services.backups import reconcile
from app.backend.services.backups.failures import BackupFailure
from app.backend.services.backups.locking import exclusive_lock

NOW = datetime(2026, 10, 22, 12, 0, 0, tzinfo=timezone.utc)
STAMP = "20261022T120000Z"
OLD = NOW.timestamp() - 3600
REL = "2026/10/21/obs_9/9_bb.jpg"


@pytest.fixture
def media(tmp_path) -> Path:
    root = tmp_path / "uploads"
    path = root / REL
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    os.utime(path, (OLD, OLD))
    return root


def _held(media: Path):
    return exclusive_lock(media / LOCK_NAME, lambda: BackupFailure("busy"))


async def test_a_second_apply_is_refused_at_once_and_moves_nothing(db, media, capsys):
    with _held(media):
        assert await run(db, apply=True, upload_path=media, store_dir=None, now=NOW) == REFUSED == 3
    out = capsys.readouterr().out
    assert out.strip() == f"restore_reconcile: another --apply is running ({media / LOCK_NAME}); nothing changed"
    assert (media / REL).read_bytes() == b"x" and not (media / "_orphaned").exists()
    # the holder finished: the next run proceeds and moves the file once
    assert await run(db, apply=True, upload_path=media, store_dir=None, now=NOW) == 0
    assert (media / "_orphaned" / STAMP / REL).read_bytes() == b"x" and not (media / REL).exists()


async def test_the_lock_is_released_after_a_run_and_after_an_exception(db, media, monkeypatch):
    assert await run(db, apply=True, upload_path=media, store_dir=None, now=NOW) == 0
    with _held(media):          # free after a normal run
        pass

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(reconcile, "plan_reconcile", boom)
    monkeypatch.setattr("app.backend.cli.restore_reconcile.plan_reconcile", boom)
    with pytest.raises(RuntimeError):
        await run(db, apply=True, upload_path=media, store_dir=None, now=NOW)
    monkeypatch.undo()
    with _held(media):          # free after an exception
        pass
    assert await run(db, apply=True, upload_path=media, store_dir=None, now=NOW) == 0


async def test_the_dry_run_takes_no_lock(db, media, capsys):
    with _held(media):
        assert await run(db, apply=False, upload_path=media, store_dir=None, now=NOW) == 0
    assert "dry run" in capsys.readouterr().out
    assert (media / REL).exists()


async def test_the_dry_run_creates_no_lock_file(db, media):
    assert await run(db, apply=False, upload_path=media, store_dir=None, now=NOW) == 0
    assert not (media / LOCK_NAME).exists()


async def test_the_lock_file_is_never_taken_for_a_media_file(db, media):
    assert await run(db, apply=True, upload_path=media, store_dir=None, now=NOW) == 0
    assert (media / LOCK_NAME).is_file()
    again = await reconcile.plan_reconcile(db, media, None, NOW)
    assert (again.orphan_files, again.failed, again.blocked) == ((), (), ())
    assert not (media / "_orphaned" / STAMP / LOCK_NAME).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
async def test_the_lock_file_is_private(db, media):
    assert await run(db, apply=True, upload_path=media, store_dir=None, now=NOW) == 0
    assert (media / LOCK_NAME).stat().st_mode & 0o777 == 0o600


async def test_an_unmarked_root_gets_no_lock_file(db, media, capsys):
    """Production without the marker (a share not mounted): --apply is refused by the marker rule and writes nothing
    at the mount point, not even the lock file"""
    assert await run(db, apply=True, upload_path=media, store_dir=None, now=NOW, require_marker=True) == REFUSED
    assert not (media / LOCK_NAME).exists()
    assert ".watch-web-media-root" in capsys.readouterr().out
    assert (media / REL).read_bytes() == b"x" and not (media / "_orphaned").exists()
