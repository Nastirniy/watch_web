"""After a restore into an empty database no id that names a file on disk is handed out again
(services/backups/id_counters.py, run by cli/restore_reconcile)"""
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from loguru import logger
from sqlmodel import select

from app.backend.cli.restore_reconcile import run
from app.backend.models.audit import AuditLog
from app.backend.services.backups import id_counters
from app.backend.services.backups.id_counters import (
    MAX_ID,
    MAX_ID_JUMP,
    DiskIds,
    IdCounterRefused,
    IdRaise,
    blocks,
    counters_of,
    disk_ids,
    needed_raises,
)
from app.backend.services.backups.reconcile import plan_reconcile

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
HEX = "0123456789abcdef"


def put(path: Path, folder: bool = False) -> Path:
    if folder:
        path.mkdir(parents=True, exist_ok=True)
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


@pytest.fixture
def media(tmp_path) -> Path:
    return put(tmp_path / "uploads", folder=True)


@pytest.fixture
def store(tmp_path) -> Path:
    return put(tmp_path / "issued", folder=True)


@pytest.fixture
def lines():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record["message"]), level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


class FakeCounters:
    def __init__(self, next_ids, fail_on=None):
        self.ids, self.fail_on, self.raised = dict(next_ids), fail_on, []

    async def next_ids(self):
        return dict(self.ids)

    async def raise_to(self, table, next_id):
        if table == self.fail_on:
            raise IdCounterRefused(table, "the database refused the ALTER TABLE (error 1205)")
        assert next_id > self.ids[table], "a counter is only ever raised"
        self.ids[table] = next_id
        self.raised.append((table, next_id))


def test_ids_are_read_from_the_names_the_application_writes(media, store):
    put(media / "2026/12/09" / "obs_017" / f"91_{HEX}.jpg")
    put(media / "2026/12/10" / "obs_1204" / f"5230_{HEX}.mp4")
    put(media / "2026/12/10" / "obs_1204" / f"12_{HEX}")                      # no extension
    put(media / "_derived/posters/005/5231.jpg")
    put(media / "_derived/storyboards/006/6002", folder=True)
    put(media / "_guides/7/31/manual.pdf")
    put(media / "_guides/9", folder=True)
    put(store / "44" / "310" / "user.p12")
    put(store / "45", folder=True)
    assert disk_ids(media, store).highest == {
        "media_files": 6002, "observations": 1204, "user_guides": 9, "user_guide_files": 31, "users": 45,
        "user_certificates": 310}
    assert disk_ids(media, None).highest == {
        "media_files": 6002, "observations": 1204, "user_guides": 9, "user_guide_files": 31}


def test_what_the_tool_moved_aside_counts_too(media, store):
    """A file brought back by hand from _orphaned or .quarantine must not meet a new row of its id"""
    put(media / "_orphaned/20261210T100000Z/2026/12/09/obs_300" / f"777_{HEX}.jpg")
    put(media / "_orphaned/20261210T100000Z/_guides/12/40/manual.pdf")
    put(store / ".quarantine/20261210T100000Z/8/99/user.p12")
    assert disk_ids(media, store).highest == {"media_files": 777, "observations": 300, "user_guides": 12,
                                      "user_guide_files": 40, "users": 8, "user_certificates": 99}


def test_a_name_that_only_looks_like_an_id_is_never_taken_for_one(media, store):
    """No guessing: only the whole name in the place the application writes it"""
    put(media / "2026/12/09/obs_017" / "9999_notes.jpg")                      # not <id>_<16 hex>
    put(media / "2026/12/09/obs_017" / f"temp_{HEX}{HEX}.jpg")                # an upload on its way
    put(media / "2026/12/09/obs_17" / f"8888_{HEX}.jpg")                      # the folder is written obs_017
    put(media / "2026/12/09/other" / f"8887_{HEX}.jpg")
    put(media / "incoming/2026/12/09/obs_500" / f"8886_{HEX}.jpg")            # not at the root
    put(media / "_tmp/2026/12/09/obs_501" / f"8885_{HEX}.jpg")
    put(media / "_derived/posters/000/7777.jpg")                              # the bucket of 7777 is 007
    put(media / "_derived/posters/007/7778.jpg.tmp-ab12cd34")
    put(media / "_derived/posters/007/07779.jpg")
    put(media / "_derived/storyboards/007/7780.old-ab12cd34", folder=True)
    put(media / "_derived/storyboards/007/7781")                              # a file, storyboards are folders
    put(media / "_guides/7/.tmp-upload/x.pdf")
    put(media / "_guides/007/5/x.pdf")
    put(media / "_guides/7/99999999999/x.pdf")                                # above INTEGER
    put(media / "_guides/notes/6/x.pdf")
    put(store / "issued-old" / "5" / "user.p12")
    put(store / "3" / "4.bak" / "user.p12")
    put(store / "0" / "1" / "user.p12")
    put(store / "12.txt")
    found = disk_ids(media, store)
    assert found.highest == {"observations": 17, "user_guides": 7, "users": 3}
    assert found.unreadable == [] and found.blocking == []


def test_an_empty_media_directory_has_no_ids(media, store):
    assert disk_ids(media, store) == DiskIds()


def test_a_missing_media_directory_or_store_is_not_an_empty_one(tmp_path, media, store):
    """A share that is not mounted must not read as "no ids on disk": the run is stopped"""
    found = disk_ids(tmp_path / "nowhere", store)
    assert found.blocking == [str(tmp_path / "nowhere")] and found.highest == {}
    found = disk_ids(media, tmp_path / "nothing")
    assert found.blocking == found.unreadable == [str(tmp_path / "nothing")]


def _unlistable(monkeypatch, *folders: Path) -> None:
    real = os.scandir

    def scandir(path):
        if Path(path) in folders:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(id_counters.os, "scandir", scandir)


def test_a_folder_that_cannot_be_listed_is_named_and_stops_the_run_unless_allowed(media, store, monkeypatch, lines):
    put(media / "2026/12/09/obs_017" / f"91_{HEX}.jpg")
    put(media / "2026/12/10/obs_018" / f"95_{HEX}.jpg")
    put(media / "_guides/7/31/manual.pdf")
    _unlistable(monkeypatch, media / "2026/12/10/obs_018", media / "_guides")
    found = disk_ids(media, store)
    assert found.highest == {"media_files": 91, "observations": 18}, "what could be read is read"
    assert found.unreadable == [str(media / "2026/12/10/obs_018"), str(media / "_guides")]
    assert found.blocking == [], "only the media directory and the store stop the run whatever the flags"
    warnings = [line for line in lines if "could not be listed (PermissionError)" in line]
    assert len(warnings) == 2, "one WARNING per folder"
    refused = blocks(found, (), False)
    assert [line.split(" cannot be listed")[0] for line in refused] == found.unreadable
    assert all("--allow-unreadable" in line for line in refused)
    assert blocks(found, (), False, allow_unreadable=True) == ()
    gone = disk_ids(media / "nowhere", store)
    assert len(blocks(gone, (), False, allow_unreadable=True)) == 1, "a missing media directory is never allowed"


def test_a_raise_too_large_is_blocked_unless_allowed():
    """A counter cannot be lowered again, and one planted file name would spend the ids of a table"""
    small = IdRaise("users", 44, 3)
    edge = IdRaise("observations", MAX_ID_JUMP + 9, 10)             # exactly MAX_ID_JUMP ids
    large = IdRaise("media_files", 2_000_000_000, 12)
    last = IdRaise("user_guides", MAX_ID - 1, 5)                    # would be raised to MAX_ID
    assert blocks(DiskIds(), (small, edge), False) == ()
    (line,) = blocks(DiskIds(), (small, large), False)
    assert line.startswith("media_files: raising the counter from 12 to 2000000001 gives up 1999999989 ids")
    assert "--allow-large-id-jump" in line
    assert blocks(DiskIds(), (small, large), True) == ()
    for allowed in (False, True):
        (line,) = blocks(DiskIds(), (last,), allowed)
        assert line.startswith(f"user_guides: an id on disk ({MAX_ID - 1}) leaves no id above it")
    assert blocks(DiskIds(), (IdRaise("user_guides", MAX_ID - 2, MAX_ID - 5),), False) == ()


def test_only_a_counter_at_or_below_an_id_on_disk_is_raised():
    on_disk = {"media_files": 5230, "users": 44, "user_guides": 9, "user_certificates": 310, "observations": 3}
    next_ids = {"media_files": 12, "users": 45, "user_guides": 9, "observations": 4, "posts": 2}
    assert needed_raises(on_disk, next_ids) == (
        IdRaise("media_files", 5230, 12), IdRaise("user_guides", 9, 9))
    assert [item.raised_to for item in needed_raises(on_disk, next_ids)] == [5231, 10]
    assert needed_raises({}, next_ids) == () and needed_raises(on_disk, {}) == ()


async def test_a_dry_run_names_the_counters_and_changes_nothing(db, media, store, capsys):
    put(media / "_derived/posters/005/5230.jpg")
    put(store / "44" / "310" / "user.p12")
    counters = FakeCounters({"media_files": 12, "users": 3, "user_certificates": 400})
    assert await run(db, apply=False, upload_path=media, store_dir=store, now=NOW, counters=counters) == 0
    out = capsys.readouterr().out
    assert "2 id counter(s) below an id found on disk\n" in out
    assert "  media_files: next id 12, highest id on disk 5230: to raise to 5231\n" in out
    assert "  users: next id 3, highest id on disk 44: to raise to 45\n" in out and "user_certificates" not in out
    assert counters.raised == []


async def test_apply_raises_the_counters_before_it_moves_anything(db, media, store, capsys):
    """The young poster is not old enough to delete, and its id is taken all the same"""
    young = put(media / "_derived/posters/005/5230.jpg")
    os.utime(young, (NOW.timestamp(),) * 2)
    orphan = put(media / "2026/12/09/obs_017" / f"91_{HEX}.jpg")
    os.utime(orphan, (NOW.timestamp() - 3600,) * 2)
    counters = FakeCounters({"media_files": 12, "observations": 18})
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=counters) == 0
    assert counters.raised == [("media_files", 5231)] and young.exists() and not orphan.exists()
    assert "1 id counter(s) below an id found on disk (raised)\n" in capsys.readouterr().out
    again = FakeCounters(counters.ids)
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=again) == 0
    assert again.raised == [], "a second run finds the counters above the ids on disk"


def _old_orphan(media: Path) -> Path:
    orphan = put(media / "2026/12/09/obs_017" / f"91_{HEX}.jpg")
    os.utime(orphan, (NOW.timestamp() - 3600,) * 2)
    return orphan


async def test_a_counter_the_database_does_not_raise_stops_the_run_with_nothing_moved(db, media, store, capsys):
    """The ALTER TABLE waits a few seconds for the table and is refused (a running api holds it): exit 3, a clear
    line, nothing moved while a new row could still get the id of a file on disk"""
    orphan = _old_orphan(media)
    counters = FakeCounters({"media_files": 12}, fail_on="media_files")
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=counters) == 3
    out = capsys.readouterr().out
    assert "REFUSED: the id counter of media_files was not raised: the database refused the ALTER TABLE" in out
    assert "nothing was moved" in out
    assert orphan.exists() and (await db.exec(select(AuditLog))).all() == []


async def test_any_other_failure_of_a_raise_stops_the_run_too(db, media, store):
    orphan = _old_orphan(media)

    class Broken(FakeCounters):
        async def raise_to(self, table, next_id):
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=Broken({"media_files": 12}))
    assert orphan.exists()


async def test_an_unmounted_directory_refuses_the_apply(db, tmp_path, media, store, capsys):
    orphan = _old_orphan(media)
    counters = FakeCounters({"media_files": 12})
    gone = tmp_path / "not-mounted"
    assert await run(db, apply=False, upload_path=media, store_dir=gone, now=NOW, counters=counters) == 0
    out = capsys.readouterr().out
    assert f"--apply WOULD BE REFUSED: {gone} cannot be read" in out
    assert f"1 folder(s) could not be listed: the ids of their files are not known\n  {gone}\n" in out
    assert await run(db, apply=True, upload_path=media, store_dir=gone, now=NOW, counters=counters) == 3
    out = capsys.readouterr().out
    assert f"REFUSED: {gone} cannot be read" in out and "nothing was changed or moved" in out
    assert counters.raised == [] and orphan.exists() and (await db.exec(select(AuditLog))).all() == []


async def test_a_large_jump_refuses_the_apply_until_it_is_allowed(db, media, store, capsys):
    orphan = _old_orphan(media)
    put(media / "_derived/posters/2000000/2000000000.jpg")              # a planted or a real name: the operator looks
    counters = FakeCounters({"media_files": 12})
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=counters) == 3
    out = capsys.readouterr().out
    assert "REFUSED: media_files: raising the counter from 12 to 2000000001" in out
    assert counters.raised == [] and orphan.exists()
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=counters,
                     allow_large_id_jump=True) == 0
    assert counters.raised == [("media_files", 2000000001)] and not orphan.exists()


async def test_a_folder_that_cannot_be_listed_refuses_the_apply_unless_allowed(db, media, store, capsys, monkeypatch):
    put(media / "_derived/posters/005/5230.jpg")
    put(media / "_derived/storyboards/005/5231", folder=True)
    _unlistable(monkeypatch, media / "_derived/posters/005")
    counters = FakeCounters({"media_files": 12})
    folder = media / "_derived/posters/005"
    assert await run(db, apply=False, upload_path=media, store_dir=store, now=NOW, counters=counters) == 0
    assert f"--apply WOULD BE REFUSED: {folder} cannot be listed" in capsys.readouterr().out
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=counters) == 3
    assert f"REFUSED: {folder} cannot be listed" in capsys.readouterr().out and counters.raised == []
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=counters,
                     allow_unreadable=True) == 0
    out = capsys.readouterr().out
    assert f"1 folder(s) could not be listed: the ids of their files are not known\n  {media / '_derived/posters/005'}\n" in out
    assert counters.raised == [("media_files", 5232)]


async def test_without_counters_the_report_says_they_were_not_checked(db, media, capsys):
    """sqlite (the tests, a development database) has no such counters: the reconcile works as before"""
    assert counters_of(db) is None
    put(media / "_derived/posters/005/5230.jpg")
    assert (await plan_reconcile(db, media, None, NOW)).id_raises is None
    assert await run(db, apply=False, upload_path=media, store_dir=None, now=NOW) == 0
    assert "id counters not checked (the database is not MariaDB)" in capsys.readouterr().out


async def test_apply_refuses_in_production_without_the_media_marker(db, media, store, capsys):
    """The precise sign of a share that is not mounted: no flag goes around it, nothing is moved"""
    orphan = put(media / "2026/12/09/obs_017" / f"91_{HEX}.jpg")
    os.utime(orphan, (NOW.timestamp() - 3600,) * 2)
    code = await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, require_marker=True,
                     allow_missing_files=True, allow_unreadable=True, allow_large_id_jump=True)
    out = capsys.readouterr().out
    assert code == 3 and "REFUSED: " in out and ".watch-web-media-root" in out and orphan.exists()
    assert await run(db, apply=False, upload_path=media, store_dir=store, now=NOW, require_marker=True) == 0
    assert "--apply WOULD BE REFUSED" in capsys.readouterr().out


async def test_apply_goes_on_with_the_media_marker(db, media, store):
    put(media / ".watch-web-media-root")
    assert await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, require_marker=True) == 0
