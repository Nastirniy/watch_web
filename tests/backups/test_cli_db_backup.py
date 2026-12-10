"""The db_backup command line: exit codes, confirmation, output (services patched; spec section 3)"""
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.backend.cli import db_backup
from app.backend.config import settings
from app.backend.enums.general import BackupLabel
from app.backend.services.backups.carry_over import CarryOverResult
from app.backend.services.backups.dump import CreateResult
from app.backend.services.backups.failures import BackupFailure
from app.backend.services.backups.manifest import FORMAT_VERSION, Manifest, backup_id, write_manifest
from app.backend.services.backups.restore import RestorePlan, RestoreRefused, RestoreResult
from app.backend.services.backups.schemas import KeptSchema

UTC = timezone.utc
STARTED = datetime(2026, 10, 22, 3, 15, 0, tzinfo=UTC)
CARRY = CarryOverResult(revocations=1, certificates_added=1, users_added=((12, "newbie"),), crl_number=4,
                        sessions_ended=2)


def manifest(started=STARTED, label=BackupLabel.SCHEDULED) -> Manifest:
    return Manifest(
        format_version=FORMAT_VERSION, id=backup_id(started, label), label=label, started_at=started,
        finished_at=started + timedelta(minutes=1), database="radio_monitoring", server_product="mariadb",
        server_version="11.8.6", dump_tool="mariadb-dump", migration_revision="028_no_actor_foreign_keys",
        tables=("t",), file="dump.sql.gz", size_bytes=2048, sha256="ab" * 32,
    )


class FakeBackend:
    def __init__(self):
        self.kept = [KeptSchema(name="radio_monitoring_before_20261021_100000",
                                created_at=datetime(2026, 10, 21, 10, tzinfo=UTC), size_bytes=5)]

    def kept_schemas(self, db):
        return self.kept

    def unsupported_objects(self, schema):
        return []


@pytest.fixture
def configured(tmp_path, monkeypatch):
    directory = tmp_path / "backups"
    directory.mkdir()
    monkeypatch.setattr(settings.backup, "dir", str(directory))
    monkeypatch.setattr(db_backup, "_backend", lambda: FakeBackend())
    monkeypatch.setattr(db_backup, "find_tools", lambda: None)
    return directory


def run(argv, stdin=""):
    import sys
    old = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        return db_backup.main(argv)
    finally:
        sys.stdin = old


def test_not_configured_exit_2(monkeypatch, capsys):
    monkeypatch.setattr(settings.backup, "dir", "")
    assert run(["list"]) == 2
    assert "MYSETTINGS_BACKUP__DIR" in capsys.readouterr().err


def test_bad_usage_exit_2(configured):
    with pytest.raises(SystemExit) as exc:
        run(["nonsense"])
    assert exc.value.code == 2


def test_create_prints_id(configured, monkeypatch, capsys):
    seen = {}

    def fake_create(cfg, db, label, *, copy, object_guard, tools=None, **kw):
        seen.update(label=label, copy=copy, guard=object_guard())
        return CreateResult(manifest=manifest(label=label), copied=None, pruned=())

    monkeypatch.setattr(db_backup, "create_backup", fake_create)
    assert run(["create", "--label", "pre-upgrade", "--no-copy"]) == 0
    assert capsys.readouterr().out.strip() == "20261022T031500Z-pre-upgrade"
    assert seen == {"label": BackupLabel.PRE_UPGRADE, "copy": False, "guard": []}


def test_create_default_label_is_manual(configured, monkeypatch, capsys):
    monkeypatch.setattr(db_backup, "create_backup", lambda cfg, db, label, **kw: CreateResult(
        manifest=manifest(label=label), copied=True, pruned=()))
    assert run(["create"]) == 0
    assert capsys.readouterr().out.strip() == "20261022T031500Z-manual"


@pytest.mark.parametrize("code, exit_code, word", [("no_space", 3, "refused"), ("dump_failed", 1, "failed")])
def test_create_failures(configured, monkeypatch, capsys, code, exit_code, word):
    def failing(*args, **kw):
        raise BackupFailure(code)

    monkeypatch.setattr(db_backup, "create_backup", failing)
    assert run(["create"]) == exit_code
    assert capsys.readouterr().err.strip() == f"{word}: {code}"


def test_list_json(configured, capsys):
    older, newer = manifest(STARTED - timedelta(days=1)), manifest()
    for m in (older, newer):
        (configured / m.id).mkdir()
        (configured / m.id / "dump.sql.gz").write_bytes(b"x")
        write_manifest(configured / m.id, m)
    (configured / "20261020T000000Z-manual").mkdir()
    assert run(["list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [b["id"] for b in data["backups"]] == [newer.id, older.id]
    assert data["backups"][0]["started_at"] == "2026-10-22T03:15:00+00:00"
    assert data["incomplete"][0]["name"] == "20261020T000000Z-manual"


def test_list_text(configured, capsys):
    m = manifest()
    (configured / m.id).mkdir()
    (configured / m.id / "dump.sql.gz").write_bytes(b"x")
    write_manifest(configured / m.id, m)
    assert run(["list"]) == 0
    out = capsys.readouterr().out
    assert m.id in out and "028_no_actor_foreign_keys" in out


def test_status_json(configured, capsys):
    assert run(["status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["summary"]["count"] == 0 and data["summary"]["stale"] is True
    assert data["previous_states"][0]["schema"] == "radio_monitoring_before_20261021_100000"


PLAN = RestorePlan(backup_id="20261022T031500Z-scheduled", label="scheduled", started_at=STARTED,
                   backup_revision="028_no_actor_foreign_keys", live_revision="028_no_actor_foreign_keys",
                   other_connections=0)
RESULT = RestoreResult(kept_schema="radio_monitoring_before_20261022_120000", carry=CARRY,
                       user_differences=[(3, "anna", "is_active True->False")])


@pytest.fixture
def restore_calls(configured, monkeypatch):
    calls = []
    monkeypatch.setattr(db_backup, "plan_restore", lambda cfg, db, ref, backend: PLAN)

    def fake_restore(cfg, db, ref, *, backend, force_connections, skip_space_check):
        calls.append((ref, force_connections, skip_space_check))
        return RESULT

    monkeypatch.setattr(db_backup, "restore_backup", fake_restore)
    return calls


def test_restore_needs_yes(restore_calls, capsys):
    assert run(["restore", "latest"], stdin="no\n") == 3
    assert "aborted" in capsys.readouterr().err
    assert restore_calls == []
    assert run(["restore", "latest"], stdin="yes\n") == 0
    assert restore_calls == [("latest", False, False)]


def test_restore_with_flags(restore_calls, capsys):
    assert run(["restore", "20261022T031500Z-scheduled", "--yes", "--force-connections", "--skip-space-check"]) == 0
    assert restore_calls == [("20261022T031500Z-scheduled", True, True)]
    out = capsys.readouterr().out
    assert "radio_monitoring_before_20261022_120000" in out
    assert "anna" in out and "is_active True->False" in out
    assert "user 12 newbie: added archived" in out
    assert "docker compose exec api python -m app.backend.cli.restore_reconcile" in out
    assert "docker compose up -d" in out


def test_restore_busy(configured, monkeypatch, capsys):
    monkeypatch.setattr(db_backup, "plan_restore", lambda cfg, db, ref, backend: PLAN)

    def busy(*args, **kw):
        raise BackupFailure("busy")

    monkeypatch.setattr(db_backup, "restore_backup", busy)
    assert run(["restore", "latest", "--yes"]) == 3
    assert capsys.readouterr().err.strip() == "refused: busy"


def test_restore_refused(configured, monkeypatch, capsys):
    monkeypatch.setattr(db_backup, "plan_restore", lambda cfg, db, ref, backend: PLAN)

    def refused(*args, **kw):
        raise RestoreRefused("unknown_revision")

    monkeypatch.setattr(db_backup, "restore_backup", refused)
    assert run(["restore", "latest", "--yes"]) == 3
    assert capsys.readouterr().err.strip() == "refused: unknown_revision"


def test_force_orphans_is_gone(configured):
    with pytest.raises(SystemExit):
        run(["restore", "latest", "--yes", "--force-orphans"])

def test_restore_always_names_the_crl_step(restore_calls, capsys):
    """The tool service has no PKI settings (seen live): the step is printed for servers with PKI either way"""
    run(["restore", "latest", "--yes"])
    assert "with PKI: docker compose exec api python -m app.backend.cli.pki crl" in capsys.readouterr().out


def test_restore_summary_counts_cancelled_moves_and_removed_events(configured, monkeypatch, capsys):
    """The carry-over cancels waiting moves and deletes outbox rows: the summary says how many, zero included"""
    carry = CarryOverResult(revocations=1, certificates_added=1, users_added=(), crl_number=4, sessions_ended=2,
                            moves_cancelled=3, events_removed=17, purges_reapplied=2)
    result = RestoreResult(kept_schema="radio_monitoring_before_20261022_120000", carry=carry, user_differences=[])
    monkeypatch.setattr(db_backup, "plan_restore", lambda cfg, db, ref, backend: PLAN)
    monkeypatch.setattr(db_backup, "restore_backup", lambda *args, **kw: result)
    assert run(["restore", "latest", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "3 waiting move(s) cancelled" in out
    assert "17 event row(s) removed" in out
    assert "2 audit purge(s) applied again" in out


def test_undo_restore(configured, monkeypatch, capsys):
    seen = []

    def fake_undo(cfg, db, schema, *, backend, force_connections):
        seen.append(schema)
        return RESULT

    monkeypatch.setattr(db_backup, "undo_restore", fake_undo)
    assert run(["undo-restore"], stdin="yes\n") == 0
    assert run(["undo-restore", "radio_monitoring_before_20261021_100000", "--yes"]) == 0
    assert seen == [None, "radio_monitoring_before_20261021_100000"]


def test_prune(configured, monkeypatch, capsys):
    monkeypatch.setattr(db_backup, "prune", lambda cfg, now, dry_run: ["20261001T031500Z-scheduled"])
    monkeypatch.setattr(db_backup, "prune_kept_schemas", lambda cfg, db, backend, now, dry_run: ["s_before_x"])
    assert run(["prune", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "20261001T031500Z-scheduled" in out and "s_before_x" in out and "would delete" in out


def test_verify(configured, monkeypatch, capsys):
    from app.backend.services.backups.restore import VerifyResult
    monkeypatch.setattr(db_backup, "verify_backup", lambda cfg, db, ref, deep, backend, skip_space_check: VerifyResult(
        backup_id="x", checksum_ok=True, gzip_ok=True, tables_ok=False, revision_ok=True))
    assert run(["verify", "latest", "--deep"]) == 1
    assert "tables: mismatch" in capsys.readouterr().out


def test_output_has_no_password(configured, monkeypatch, capsys):
    monkeypatch.setattr(settings.database, "password", "pw-that-must-not-leak")
    monkeypatch.setattr(db_backup, "create_backup", lambda *a, **kw: CreateResult(
        manifest=manifest(), copied=None, pruned=()))
    for argv in (["create"], ["list"], ["status"], ["status", "--json"]):
        run(argv)
        captured = capsys.readouterr()
        assert "pw-that-must-not-leak" not in captured.out + captured.err


def test_prune_takes_the_lock(configured, monkeypatch, capsys):
    """A prune beside a restore must not drop the schema the restore just filled (review)"""
    from app.backend.services.backups.locking import writer_lock
    monkeypatch.setattr(db_backup, "prune", lambda cfg, now, dry_run: [])
    monkeypatch.setattr(db_backup, "prune_kept_schemas", lambda cfg, db, backend, now, dry_run: [])
    with writer_lock(configured):
        assert run(["prune"]) == 3
    assert capsys.readouterr().err.strip() == "refused: busy"
    assert run(["prune"]) == 0


def test_space_refusal_is_exit_3(configured, monkeypatch, capsys):
    monkeypatch.setattr(db_backup, "plan_restore", lambda cfg, db, ref, backend: PLAN)

    def refused(*args, **kw):
        raise RestoreRefused("space_unknown")

    monkeypatch.setattr(db_backup, "restore_backup", refused)
    assert run(["restore", "latest", "--yes"]) == 3
    assert "refused: space_unknown" in capsys.readouterr().err


@pytest.mark.parametrize(("size_bytes", "shown"), [
    (0, "0 B"), (1023, "1023 B"), (1024, "1.0 KiB"), (1536, "1.5 KiB"), (1024 ** 2 - 1, "1024.0 KiB"),
    (1024 ** 2, "1.0 MiB"), (1024 ** 3, "1.0 GiB"), (5 * 1024 ** 4, "5120.0 GiB"),
])
def test_sizes_are_shown_in_binary_units(size_bytes, shown):
    """The size column of list and status: bytes as a whole number, then KiB, MiB and GiB, which has no upper bound"""
    assert db_backup._size(size_bytes) == shown


# ---------------------------------------------------------------- a restore into an empty database

def test_restore_into_an_empty_database_says_so(configured, monkeypatch, capsys):
    import dataclasses
    empty_plan = dataclasses.replace(PLAN, live_revision=None, live_tables=0)
    empty_result = dataclasses.replace(RESULT, user_differences=[], replaced_tables=0)
    monkeypatch.setattr(db_backup, "plan_restore", lambda cfg, db, ref, backend: empty_plan)
    monkeypatch.setattr(db_backup, "restore_backup", lambda *args, **kw: empty_result)
    assert run(["restore", "latest"], stdin="yes\n") == 0
    out = capsys.readouterr().out
    assert "revision none" in out and "the live database holds no tables" in out
    assert "the database held no tables: nothing was replaced" in out
    assert "before users are let in, migrate and run restore_reconcile --apply" in out
    assert "undo-restore swaps them back" not in out
    assert "docker compose up -d" in out


def test_a_restore_the_carry_over_refuses_is_one_line_never_a_traceback(configured, monkeypatch, capsys):
    """The real restore_backup over a backend whose live data cannot be carried: exit 3 and the code"""
    from pathlib import Path

    from app.backend.config import BackupConfig, DatabaseConfig
    from tests.backup_fakes import FakeBackend as RecordingBackend
    from tests.backup_fakes import put_backup

    put_backup(Path(configured))
    monkeypatch.setattr(db_backup, "_backend", lambda: RecordingBackend(fail_on="live_incomplete"))
    monkeypatch.setattr(db_backup.settings, "backup", BackupConfig(dir=str(configured)))
    monkeypatch.setattr(db_backup.settings, "database", DatabaseConfig(name="db", user="u", password="p"))
    assert run(["restore", "latest", "--yes", "--skip-space-check"]) == 3
    assert capsys.readouterr().err.strip() == "refused: live_data_incomplete"
