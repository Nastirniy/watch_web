"""Backups: a Ctrl-C during a restore, and two restore_reconcile runs at once"""
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.backend.config import BackupConfig, DatabaseConfig
from app.backend.services.backups import reconcile
from app.backend.services.backups.reconcile import ReconcileReport, apply_reconcile
from app.backend.services.backups.restore import restore_backup, undo_restore
from app.backend.services.backups.schemas import KeptSchema, is_droppable, staging_name
from tests.backup_fakes import FakeBackend, put_backup

DB = DatabaseConfig(name="db", user="u", password="p")
NOW = datetime(2026, 10, 22, 12, 0, 0, tzinfo=timezone.utc)
OLD = NOW.timestamp() - 3600
STAMP = "20261022T120000Z"


@pytest.mark.parametrize("step", ["load_dump", "list_tables", "carry_over", "user_differences",
                                  "bump_auto_increment", "swap"])
def test_ctrl_c_during_a_restore_drops_what_the_run_made(tmp_path, step):
    cfg = BackupConfig(dir=str(tmp_path / "backups"))
    put_backup(Path(cfg.dir))
    backend = FakeBackend(interrupt_on=step)
    with pytest.raises(KeyboardInterrupt):
        restore_backup(cfg, DB, "latest", backend=backend, now=lambda: NOW, skip_space_check=True)
    staging = staging_name("db")
    assert is_droppable("db", staging)
    drops = [c[1] for c in backend.calls if c[0] == "drop_schema"]
    # the staging schema is dropped after the last time it was created
    last_create = max(i for i, c in enumerate(backend.calls) if c[:2] == ("create_schema", staging))
    assert any(c[:2] == ("drop_schema", staging) for c in backend.calls[last_create:])
    # a kept schema this run created (empty) is dropped too; the live schema is never dropped or swapped in
    created = [c[1] for c in backend.calls if c[0] == "create_schema" and c[1] != staging]
    for kept in created:
        assert ("drop_schema", kept) in backend.calls
    assert "db" not in drops
    assert backend.audits == []
    # the writer lock is free again: the next restore runs
    fresh = FakeBackend()
    result = restore_backup(cfg, DB, "latest", backend=fresh, now=lambda: NOW, skip_space_check=True)
    assert result.kept_schema.startswith("db_before_")
    assert any(c[0] == "swap" for c in fresh.calls)


@pytest.mark.parametrize("undo", [False, True])
def test_ctrl_c_after_the_swap_still_leaves_the_audit_row(tmp_path, undo):
    """Live check E3 (2026-12-15): a SIGINT while the emptied staging schema was being dropped left a restore in effect
    without its audit row. The row is written right after the swap, before any clean-up"""
    cfg = BackupConfig(dir=str(tmp_path / "backups"))
    put_backup(Path(cfg.dir))
    if undo:
        backend = FakeBackend(interrupt_on="drop_schema_after_swap", kept=[KeptSchema(name="db_before_20261022_110000", created_at=NOW,
                                                                                       size_bytes=1)])
        with pytest.raises(KeyboardInterrupt):
            undo_restore(cfg, DB, None, backend=backend, now=lambda: NOW)
        assert [c[2] for c in backend.calls if c[0] == "audit"] == ["undo_restore"]
    else:
        backend = FakeBackend(interrupt_on="drop_schema_after_swap")
        with pytest.raises(KeyboardInterrupt):
            restore_backup(cfg, DB, "latest", backend=backend, now=lambda: NOW, skip_space_check=True)
        assert [c[2] for c in backend.calls if c[0] == "audit"] == ["restore"]
    names = [c[0] for c in backend.calls]
    assert names.index("swap") < names.index("audit")


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    os.utime(path, (OLD, OLD))


def test_a_second_apply_of_the_same_plan_moves_nothing_again(tmp_path):
    """Run one after the other, the second finds the files gone: nothing moved twice, nothing failed"""
    media = tmp_path / "uploads"
    names = [f"2026/10/21/obs_{n}/{n}_aa.jpg" for n in range(5)]
    for rel in names:
        _touch(media / rel)
    plan = ReconcileReport(orphan_files=tuple(names))
    first = apply_reconcile(plan, media, None, NOW)
    second = apply_reconcile(plan, media, None, NOW)
    assert first.orphan_files == tuple(names) and first.failed == ()
    assert second.orphan_files == () and second.failed == ()
    for rel in names:
        assert (media / "_orphaned" / STAMP / rel).read_bytes() == b"x"


@pytest.mark.xfail(strict=True, reason="restore_reconcile has no lock: two --apply runs that planned the same file "
                                       "at once race between the checks and os.replace, and the loser reports the "
                                       "file as failed (exit 1) instead of waiting or refusing")
def test_two_concurrent_applies_do_not_fail_the_loser(tmp_path, monkeypatch):
    """The run that loses the race is interleaved deterministically: the other run does its whole apply between the
    first run's checks and its move. The file moves once (os.replace), but the loser answers failed"""
    media = tmp_path / "uploads"
    rel = "2026/10/21/obs_9/9_bb.jpg"
    _touch(media / rel)
    plan = ReconcileReport(orphan_files=(rel,))
    real_move = reconcile._move
    inner: list[ReconcileReport] = []

    def interleaved(*args, **kwargs):
        if not inner:
            inner.append(apply_reconcile(plan, media, None, NOW))
        return real_move(*args, **kwargs)

    monkeypatch.setattr(reconcile, "_move", interleaved)
    outer = apply_reconcile(plan, media, None, NOW)
    monkeypatch.undo()
    moved = (media / "_orphaned" / STAMP / rel)
    assert moved.read_bytes() == b"x" and not (media / rel).exists()      # once, nothing lost
    assert len(inner[0].orphan_files) + len(outer.orphan_files) == 1
    assert inner[0].failed == () and outer.failed == ()
