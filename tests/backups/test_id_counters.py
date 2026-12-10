"""After a restore into an empty database no id that names a file on disk is handed out again
(services/backups/id_counters.py, run by cli/restore_reconcile)"""
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlmodel import select

from app.backend.cli.restore_reconcile import run
from app.backend.models.audit import AuditLog
from app.backend.services.backups.id_counters import IdRaise, counters_of, disk_ids, needed_raises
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


class FakeCounters:
    def __init__(self, next_ids, fail_on=None):
        self.ids, self.fail_on, self.raised = dict(next_ids), fail_on, []

    async def next_ids(self):
        return dict(self.ids)

    async def raise_to(self, table, next_id):
        if table == self.fail_on:
            raise RuntimeError("refused")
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
    assert disk_ids(media, store) == {
        "media_files": 6002, "observations": 1204, "user_guides": 9, "user_guide_files": 31, "users": 45,
        "user_certificates": 310}
    assert disk_ids(media, None) == {
        "media_files": 6002, "observations": 1204, "user_guides": 9, "user_guide_files": 31}


def test_what_the_tool_moved_aside_counts_too(media, store):
    """A file brought back by hand from _orphaned or .quarantine must not meet a new row of its id"""
    put(media / "_orphaned/20261210T100000Z/2026/12/09/obs_300" / f"777_{HEX}.jpg")
    put(media / "_orphaned/20261210T100000Z/_guides/12/40/manual.pdf")
    put(store / ".quarantine/20261210T100000Z/8/99/user.p12")
    assert disk_ids(media, store) == {"media_files": 777, "observations": 300, "user_guides": 12,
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
    assert disk_ids(media, store) == {"observations": 17, "user_guides": 7, "users": 3}


def test_empty_or_missing_directories_have_no_ids(tmp_path, media):
    assert disk_ids(media, None) == {} and disk_ids(tmp_path / "nowhere", tmp_path / "nothing") == {}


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


async def test_a_counter_that_cannot_be_raised_stops_the_run_with_nothing_moved(db, media, store):
    orphan = put(media / "2026/12/09/obs_017" / f"91_{HEX}.jpg")
    os.utime(orphan, (NOW.timestamp() - 3600,) * 2)
    counters = FakeCounters({"media_files": 12}, fail_on="media_files")
    with pytest.raises(RuntimeError):
        await run(db, apply=True, upload_path=media, store_dir=store, now=NOW, counters=counters)
    assert orphan.exists(), "nothing is moved while a new row could still get the id of a file on disk"
    assert (await db.exec(select(AuditLog))).all() == []


async def test_without_counters_the_report_says_they_were_not_checked(db, media, capsys):
    """sqlite (the tests, a development database) has no such counters: the reconcile works as before"""
    assert counters_of(db) is None
    put(media / "_derived/posters/005/5230.jpg")
    assert (await plan_reconcile(db, media, None, NOW)).id_raises is None
    assert await run(db, apply=False, upload_path=media, store_dir=None, now=NOW) == 0
    assert "id counters not checked (the database is not MariaDB)" in capsys.readouterr().out
