"""The sweep of leftover report files (services/reports/files.py, media_tools sweep-report-temp)"""
import os
import time

from app.backend.cli import media_tools
from app.backend.config import settings
from app.backend.services.reports import files as report_files

NAME_OLD = "report_" + "a" * 32 + ".xlsx"
NAME_YOUNG = "report_" + "b" * 32 + ".xlsx"


def _make(folder, name, age_hours):
    path = folder / name
    path.write_bytes(b"xy")
    stamp = time.time() - age_hours * 3600
    os.utime(path, (stamp, stamp))
    return path


def test_sweep_removes_old_report_files_only(tmp_path):
    folder = tmp_path / report_files.REPORT_DIR_NAME
    folder.mkdir()
    old = _make(folder, NAME_OLD, 2)
    young = _make(folder, NAME_YOUNG, 0.1)
    other = _make(folder, "notes.xlsx", 5)
    odd = _make(folder, "report_x.xlsx", 5)
    result = report_files.sweep_report_temp(tmp_path)
    assert (result.files, result.bytes, result.skipped) == (1, 2, 0)
    assert not old.exists()
    assert young.exists() and other.exists() and odd.exists()


def test_sweep_of_an_empty_or_missing_folder_is_a_no_op(tmp_path):
    assert report_files.sweep_report_temp(tmp_path / "nothing").files == 0
    (tmp_path / report_files.REPORT_DIR_NAME).mkdir()
    assert report_files.sweep_report_temp(tmp_path).files == 0


def test_sweep_leaves_a_directory_and_a_link_of_the_report_name(tmp_path):
    folder = tmp_path / report_files.REPORT_DIR_NAME
    folder.mkdir()
    (folder / NAME_OLD).mkdir()
    target = tmp_path / "target.bin"
    target.write_bytes(b"keep")
    link = folder / NAME_YOUNG.replace("b", "c")
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        link = None
    stamp = time.time() - 5 * 3600
    os.utime(folder / NAME_OLD, (stamp, stamp))
    assert report_files.sweep_report_temp(tmp_path).files == 0
    assert (folder / NAME_OLD).is_dir() and target.exists()
    if link is not None:
        assert link.is_symlink()


def test_media_tools_sweep_report_temp(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(settings.storage, "temp_path", str(tmp_path))
    folder = tmp_path / report_files.REPORT_DIR_NAME
    folder.mkdir()
    old = _make(folder, NAME_OLD, 3)
    assert media_tools.main(["sweep-report-temp"]) == 0
    assert not old.exists()
    assert "removed 1 file(s)" in capsys.readouterr().out
