"""After a restore: the media directory and the PKI store against the restored rows (spec section 8.3).

A rollback restores rows, not files. Files of rows the restore took away (uploads, certificate packages made after
the backup) are moved aside, never deleted: media to <upload_path>/_orphaned/<time>/<same path>, packages (private
keys) to <store_dir>/.quarantine/<time>/<user_id>/<certificate_id>/. Derived files (posters, storyboards) of ids
without a row are deleted: they are rebuilt from the original when needed. A row whose original sits under
_orphaned (an undo after an apply) gets it back. Nothing younger than MIN_AGE_SECONDS is moved: an upload or an issue
may be on its way.

User guide files (<upload_path>/_guides/<guide_id>/<file_id>/<stored_name>, services/files/store.py) are not media:
the media walk skips _guides and a walk of their own compares them with user_guide_files rows, live or archived
(archiving never removes a file). A file no row names by its guide_id, file_id and stored_name moves to
_orphaned/<time>/_guides/<same path>; a .tmp- folder of an interrupted upload (_guides/<guide_id>/.tmp-...) moves
there as a whole once it and everything in it is older than MIN_AGE_SECONDS (younger: an upload on its way). A
guide file counts as old only when its folder is old too: the upload renames the folder into place just before it
commits the row, and the file keeps the older time of the spooled copy. A file's folder (_guides/<guide_id>/
<file_id>) no row names moves as a whole, empty or not, and so does a guide's folder no row names (a folder whose
name is no id included): after a restore the id counters of tables the backup lacks start again at 1, and a new row
should not meet an old folder of its id. A folder moves whole only when it and everything in it is old and it holds
no hidden, NAS or Windows metadata name (_ours: those stay where they are, as in the media walk; its files then move
one by one). Such a folder left in place never blocks an upload: the store reuses an empty folder at a new file's
place and moves anything else there to _orphaned/<time>/ itself (store._clear_place). A row whose file is nowhere is
listed (MissingGuideFile); one whose file sits under _orphaned gets it back, as a media original does, with the
folders it needs made 0750 as the store makes them.

plan_reconcile also reads the ids on disk (id_counters.disk_ids, young files included) against the id counters and
lists the raises apply needs (raise_id_counters runs them before anything moves); it fills `blocked`, and the CLI
then changes nothing, when a folder cannot be listed, a raise is too large (id_counters.blocks) or not one file of a
kind the database holds is on disk (_absent_files: a share that is not mounted). newest_rows and proof_of are the
media root check's proof (bootstrap/media_root.py), on the same path rule as the walk.
"""
import asyncio
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Iterator, Optional, Sequence, TypeVarTuple

from loguru import logger
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import Select

from app.backend.models.media import POSTER_DIR, MediaFile
from app.backend.models.storyboard import STORYBOARD_DIR
from app.backend.models.user_certificate import UserCertificate
from app.backend.models.user_guide import UserGuideFile
from app.backend.services.backups.id_counters import (
    QUARANTINE_DIR,
    DiskIds,
    IdCounters,
    IdRaise,
    blocks,
    disk_ids,
    needed_raises,
)
from app.backend.services.files.store import GUIDE_DIR_MODE, GUIDES_DIR, ORPHANED_DIR, TEMP_PREFIX, guide_file_path
from app.backend.utils.columns import not_archived
from app.backend.utils.datetime_utils import as_utc

SKIPPED_TOP = frozenset({"_derived", "_tmp", ORPHANED_DIR, GUIDES_DIR})   # _guides has a walk of its own
# Never ours at any level: hidden files and in-flight copies (.tmp-...), NAS snapshot / index / recycle folders
# (.snapshot, @eaDir, #recycle, .AppleDouble), and the folder metadata of file systems and Windows Explorer (any case)
SKIPPED_PREFIXES = (".", "@", "#")
SKIPPED_NAMES = frozenset({"lost+found", "thumbs.db", "desktop.ini"})


MIN_AGE_SECONDS = 600


def _ours(name: str) -> bool:
    return not name.startswith(SKIPPED_PREFIXES) and name.lower() not in SKIPPED_NAMES

_logger = logger.bind(module="backups")


@dataclass(frozen=True)
class MissingGuideFile:
    """A user_guide_files row (live or archived) whose file is not at _guides/<guide_id>/<file_id>/<stored_name>"""
    guide_id: int
    file_id: int
    file_name: str


@dataclass(frozen=True)
class ReconcileReport:
    orphan_files: tuple[str, ...] = ()        # relative to upload_path: no media_files row names them
    stale_derived: tuple[str, ...] = ()       # relative to upload_path: posters / storyboards of ids without a row
    returned_originals: tuple[str, ...] = ()  # relative to upload_path, under _orphaned: a row names them again
    missing_originals: tuple[int, ...] = ()   # media_files ids whose original is nowhere
    orphan_packages: tuple[str, ...] = ()     # <user_id>/<certificate_id> folders no user_certificates row names
    failed: tuple[str, ...] = ()              # what apply could not do (logged)
    # relative to upload_path, under _guides: files no user_guide_files row names, .tmp- folders of interrupted uploads
    orphan_guide_files: tuple[str, ...] = ()
    missing_guide_files: tuple[MissingGuideFile, ...] = ()   # rows whose file is nowhere
    # counters that would hand out an id a file or folder on disk carries (id_counters.py); None: not checked (the
    # database has no such counters: sqlite)
    id_raises: Optional[tuple[IdRaise, ...]] = None
    unreadable_folders: tuple[str, ...] = ()     # could not be listed while the ids were read (logged)
    # why --apply must not run (id_counters.blocks: a folder unreadable, a raise too large; _absent_files: the
    # database holds files and none is on disk): nothing is changed or moved
    blocked: tuple[str, ...] = ()


def _stamp(now: datetime) -> str:
    return f"{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"


def _old(path: Path, now: datetime) -> bool:
    """Older than MIN_AGE_SECONDS; a file gone meanwhile or a broken symlink is not (it is left alone)"""
    try:
        return path.stat().st_mtime <= now.timestamp() - MIN_AGE_SECONDS
    except FileNotFoundError:
        return False


def _old_tree(folder: Path, now: datetime) -> bool:
    """The folder and everything in it older than MIN_AGE_SECONDS (a copy still being written keeps it young)"""
    if not _old(folder, now):
        return False
    for current, dirs, files in os.walk(folder):
        here = Path(current)
        if not all(_old(here / name, now) for name in (*dirs, *files)):
            return False
    return True


def _media_files(root: Path, now: datetime) -> Iterator[str]:
    """Relative paths of the old enough files of the media directory, outside _derived, _tmp, _orphaned and
    _guides"""
    for current, dirs, files in os.walk(root):
        here = Path(current)
        dirs[:] = [d for d in dirs if _ours(d) and not (here == root and d in SKIPPED_TOP)]
        for name in files:
            if not _ours(name):
                continue
            path = here / name
            if _old(path, now):
                yield path.relative_to(root).as_posix()


def _only_ours(folder: Path) -> bool:
    """Nothing in the folder, at any depth, is a hidden or NAS name; the .tmp- folders of uploads directly in a
    guide's folder (and what they hold) are the exception"""
    guide_level = folder.parent.name == GUIDES_DIR
    for current, dirs, files in os.walk(folder):
        here = Path(current)
        temporary = {d for d in dirs if guide_level and here == folder and d.startswith(TEMP_PREFIX)}
        if not all(_ours(name) for name in (*dirs, *files) if name not in temporary):
            return False
        dirs[:] = [d for d in dirs if d not in temporary]
    return True


@dataclass(frozen=True)
class _GuideWalk:
    """What the walk of _guides found, relative to upload_path"""
    files: tuple[str, ...]          # old files whose folder is old too
    temporary: tuple[str, ...]      # .tmp- folders of interrupted uploads, old with everything in them
    folders: tuple[str, ...]        # guide and file folders (_guides/<g>, _guides/<g>/<f>) that may move whole


def _guide_files(root: Path, now: datetime) -> _GuideWalk:
    """The old enough files under _guides (file and folder old), the .tmp- folders of interrupted uploads
    (_guides/<guide_id>/.tmp-...: old with everything in them), and the guide and file folders that are old with
    everything in them and hold only our names; other hidden and NAS names are skipped as in the media walk"""
    guides = root / GUIDES_DIR
    if not guides.is_dir():
        return _GuideWalk((), (), ())
    files: list[str] = []
    temporary: list[str] = []
    folders: list[str] = []
    for current, dirs, names in os.walk(guides):
        here = Path(current)
        depth = len(here.relative_to(guides).parts)     # 1: a guide's folder, 2: a file's folder
        if depth == 1:      # where an upload writes its .tmp- folder
            temporary.extend((here / d).relative_to(root).as_posix() for d in dirs
                             if d.startswith(TEMP_PREFIX) and _old_tree(here / d, now))
        if depth in (1, 2) and _old_tree(here, now) and _only_ours(here):
            folders.append(here.relative_to(root).as_posix())
        dirs[:] = [d for d in dirs if _ours(d)]
        for name in names:
            if _ours(name) and _old(here / name, now) and _old(here, now):
                files.append((here / name).relative_to(root).as_posix())
    return _GuideWalk(tuple(files), tuple(temporary), tuple(folders))


# (id, file_path, stored_filename) of media_files; (id, guide_id, stored_name, file_name) of user_guide_files
MediaRow = tuple[int, str, str]
GuideRow = tuple[int, int, str, str]


def _guide_orphans(walk: _GuideWalk, guide_rows: Sequence[GuideRow], named: set[str]) -> tuple[str, ...]:
    """What moves to _orphaned: a guide's folder no row names, as a whole; else a file's folder no row names, as a
    whole; else each .tmp- folder and each file no row names"""
    guides_named = {str(guide_id) for _, guide_id, _, _ in guide_rows}
    folders_named = {f"{guide_id}/{file_id}" for file_id, guide_id, _, _ in guide_rows}
    whole = [rel for rel in walk.folders
             if len(parts := PurePosixPath(rel).parts[1:]) == 1 and parts[0] not in guides_named]
    whole += [rel for rel in walk.folders
              if len(parts := PurePosixPath(rel).parts[1:]) == 2 and "/".join(parts) not in folders_named
              and f"{GUIDES_DIR}/{parts[0]}" not in whole]

    def inside_whole(rel: str) -> bool:
        return any(rel.startswith(f"{folder}/") for folder in whole)

    rest = [rel for rel in walk.temporary if not inside_whole(rel)]
    rest += [rel for rel in walk.files if rel not in named and not inside_whole(rel)]
    return tuple(sorted((*whole, *rest)))


def _derived(root: Path, now: datetime) -> list[tuple[str, int]]:
    """(relative path, media id) of the old enough posters and storyboard folders"""
    found = []
    posters = root / POSTER_DIR
    if posters.is_dir():
        for path in sorted(posters.glob("*/*.jpg")):
            if path.stem.isdigit() and _old(path, now):
                found.append((path.relative_to(root).as_posix(), int(path.stem)))
    storyboards = root / STORYBOARD_DIR
    if storyboards.is_dir():
        for path in sorted(storyboards.glob("*/*")):
            if path.is_dir() and path.name.isdigit() and _old(path, now):
                found.append((path.relative_to(root).as_posix(), int(path.name)))
    return found


def _relative(file_path: str, root: Path) -> Optional[str]:
    """A row's path as the walk sees it: relative to root, forward slashes; None for an absolute path outside root
    (rows from before migration 001 may hold absolute paths, rows written on Windows backslashes)"""
    path = Path(file_path.replace("\\", "/"))
    if path.is_absolute():
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return None
    return PurePosixPath(file_path.replace("\\", "/")).as_posix()


FILE_PRESENT, FILE_MISSING, FILE_DENIED = "present", "missing", "denied"


def file_state(path: Path) -> str:
    """present, missing, or denied (a permission problem or another error reading it: not the same as missing)"""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return FILE_MISSING
    except OSError:
        return FILE_DENIED
    return FILE_PRESENT


def _media_row_path(upload_path: Path, file_path: str) -> Path:
    rel = _relative(file_path, upload_path)
    return upload_path / rel if rel else Path(file_path)


def media_row_present(upload_path: Path, file_path: str) -> bool:
    """Whether the file a media row names is on disk: the one path rule of the walk (_relative), also the media
    root check's proof (bootstrap/media_root.py)"""
    return file_state(_media_row_path(upload_path, file_path)) == FILE_PRESENT


def guide_row_present(upload_path: Path, row: GuideRow) -> bool:
    return file_state(_guide_row_path(upload_path, row)) == FILE_PRESENT


def _guide_row_path(upload_path: Path, row: GuideRow) -> Path:
    file_id, guide_id, stored_name, _ = row
    return upload_path / guide_file_path(guide_id, file_id, stored_name)


ROOT_SAMPLE = 5     # the newest live rows of each kind that the media root check looks for on disk
# A row is committed before its file is moved into place (a copy to a share takes minutes, and a deploy may stop the
# api in the middle): the check leaves younger rows out
ROOT_MIN_AGE = timedelta(minutes=15)


@dataclass(frozen=True)
class RootProof:
    """What the newest live rows say about a media directory: how many were looked for, how many files are there,
    how many are not (denied: not readable, a permission problem, counted among the missing)"""
    media_rows: int = 0
    guide_rows: int = 0
    present: int = 0
    missing: int = 0
    denied: int = 0

    @property
    def has_rows(self) -> bool:
        return self.media_rows + self.guide_rows > 0

    @property
    def proven(self) -> bool:
        """At least one sampled file is there and more are there than are not: a folder that holds the files of the
        newest rows is the root they were written to, even when an upload was cut short (a row without its file).
        An empty or stale folder has none of them and never proves"""
        return self.present >= 1 and self.present > self.missing


_Ts = TypeVarTuple("_Ts")


def _no_table(exc: DBAPIError) -> bool:
    code = getattr(exc.orig, "args", (None,))[0]
    return code in (1146, 1049) or "no such table" in str(exc.orig)


async def _newest(session: AsyncSession, query: Select[*_Ts]) -> list[tuple[*_Ts]]:
    """A kind whose table does not exist yet (a database from before it) has no rows"""
    try:
        return list((await session.exec(query)).all())
    except (OperationalError, ProgrammingError) as exc:
        if not _no_table(exc):
            raise
        await session.rollback()
        return []


async def newest_rows(session: AsyncSession, count: int = ROOT_SAMPLE,
                      now: Optional[datetime] = None) -> tuple[list[MediaRow], list[GuideRow]]:
    """The newest live (not archived) media rows and user guide file rows older than ROOT_MIN_AGE, `count` of each
    kind. A database whose rows are all archived has none to offer (the check then counts it as no rows)"""
    cutoff = as_utc((now or datetime.now(timezone.utc)) - ROOT_MIN_AGE)
    media = await _newest(session, select(MediaFile.id, MediaFile.file_path, MediaFile.stored_filename)
                          .where(not_archived(MediaFile), col(MediaFile.uploaded_at) < cutoff)
                          .order_by(col(MediaFile.id).desc()).limit(count))
    guides = await _newest(session, select(UserGuideFile.id, UserGuideFile.guide_id, UserGuideFile.stored_name,
                                           UserGuideFile.file_name)
                           .where(not_archived(UserGuideFile), col(UserGuideFile.created_at) < cutoff)
                           .order_by(col(UserGuideFile.id).desc()).limit(count))
    return media, guides


def proof_of(upload_path: Path, media: Sequence[MediaRow], guides: Sequence[GuideRow]) -> RootProof:
    """Look the sampled rows up on disk (blocking: run it under a deadline)"""
    states = [file_state(_media_row_path(upload_path, file_path)) for _, file_path, _ in media]
    states += [file_state(_guide_row_path(upload_path, row)) for row in guides]
    present = states.count(FILE_PRESENT)
    return RootProof(media_rows=len(media), guide_rows=len(guides), present=present,
                     missing=len(states) - present, denied=states.count(FILE_DENIED))


async def _rows(session: AsyncSession) -> list[MediaRow]:
    return list((await session.exec(select(MediaFile.id, MediaFile.file_path, MediaFile.stored_filename))).all())


async def _guide_rows(session: AsyncSession) -> list[GuideRow]:
    return list((await session.exec(select(UserGuideFile.id, UserGuideFile.guide_id, UserGuideFile.stored_name,
                                           UserGuideFile.file_name).order_by(col(UserGuideFile.id)))).all())


def _returned(upload_path: Path, rel: str) -> Optional[str]:
    """The latest copy of rel under _orphaned/<time>/ (relative to upload_path), None when there is none"""
    orphaned = upload_path / ORPHANED_DIR
    copies = sorted(orphaned.glob(f"*/{rel}")) if orphaned.is_dir() else []
    return copies[-1].relative_to(upload_path).as_posix() if copies else None


def _packages(store: Path, named: set[str], now: datetime) -> list[str]:
    orphans = []
    for user_dir in sorted(store.iterdir()):
        if not user_dir.is_dir() or not user_dir.name.isdigit():
            continue
        for folder in sorted(user_dir.iterdir()):
            key = f"{user_dir.name}/{folder.name}"
            if folder.is_dir() and folder.name.isdigit() and key not in named and _old(folder, now):
                orphans.append(key)
    return orphans


def _classify_rows(upload_path: Path, rows: Sequence[MediaRow],
                   guide_rows: Sequence[GuideRow]) -> tuple[list[str], list[int], set[str], list[MissingGuideFile]]:
    """Which rows have their file, which get one back from _orphaned and which are missing: every row is looked
    up on disk, so the whole pass runs in one thread (never one hop per row)"""
    returned: list[str] = []
    missing: list[int] = []
    for media_id, file_path, _ in sorted(rows):
        rel = _relative(file_path, upload_path)
        if media_row_present(upload_path, file_path):
            continue
        if rel is None:
            missing.append(media_id)
            continue
        copy = _returned(upload_path, rel)
        if copy:
            returned.append(copy)
        else:
            missing.append(media_id)
    guide_named: set[str] = set()
    missing_guides: list[MissingGuideFile] = []
    for file_id, guide_id, stored_name, file_name in guide_rows:
        rel = guide_file_path(guide_id, file_id, stored_name)
        guide_named.add(rel)
        if guide_row_present(upload_path, (file_id, guide_id, stored_name, file_name)):
            continue
        copy = _returned(upload_path, rel)
        if copy:
            returned.append(copy)
        else:
            missing_guides.append(MissingGuideFile(guide_id=guide_id, file_id=file_id, file_name=file_name))
    return returned, missing, guide_named, missing_guides


def _absent_files(upload_path: Path, store_dir: Optional[Path], media: int, media_missing: int, guides: int,
                  guides_missing: int, packages: int, packages_missing: int) -> tuple[str, ...]:
    """A share that is not mounted is an empty folder (the mount point, or the folder Docker makes for a bind mount
    whose host path is missing): it lists fine and holds nothing. What gives it away is the database: it holds
    files, and not one of them is where its row says. Then nothing may be concluded from the disk, neither "no ids
    to raise the counters past" nor "these files have no rows". One line per kind of file wholly absent; a
    database without such rows (a new server) says nothing and blocks nothing"""
    lines = []
    for count, missing, what, where in (
            (media, media_missing, "media file", upload_path),
            (guides, guides_missing, "user guide file", upload_path / GUIDES_DIR),
            (packages, packages_missing, "certificate package", store_dir)):
        if count and missing == count:
            lines.append(f"none of the {count} {what}(s) the database holds is on disk under {where}: is the "
                         f"directory mounted? If the files are really lost, run again with --allow-missing-files")
    return tuple(lines)


def _packages_missing(store_dir: Path, named: set[str]) -> int:
    return sum(1 for key in named if not (store_dir / key).is_dir())


async def raise_id_counters(counters: IdCounters, raises: Sequence[IdRaise]) -> None:
    """Raise each counter past the ids found on disk, before anything is moved. A refusal (IdCounterRefused) ends
    the run with nothing moved; counters raised before the refused one stay raised (each ALTER TABLE commits by
    itself, and a counter that is higher than needed costs nothing)"""
    for item in raises:
        await counters.raise_to(item.table, item.raised_to)
        _logger.warning(f"Reconcile: the id counter of {item.table} was at {item.next_id} and files on disk carry "
                        f"ids up to {item.highest_on_disk}: raised to {item.raised_to}")


async def plan_reconcile(session: AsyncSession, upload_path: Path, store_dir: Optional[Path],
                         now: datetime, counters: Optional[IdCounters] = None,
                         allow_large_id_jump: bool = False, allow_unreadable: bool = False,
                         allow_missing_files: bool = False) -> ReconcileReport:
    # Files first, rows after: a row is committed before its file or poster lands, so every file listed here has
    # its row in the snapshot read below (an upload during the walk is never taken for an orphan). A guide file
    # lands before its row commits: the age of its folder (renamed into place right before the commit) guards it
    files = list(_media_files(upload_path, now))
    guide_files = _guide_files(upload_path, now)
    derived = _derived(upload_path, now)
    # The ids on disk, of everything there, young files included (an id is taken whether or not its file is old
    # enough to move); still files first: the counters are the first read of the database
    id_raises, found = None, DiskIds()
    if counters is not None:
        found = await asyncio.to_thread(disk_ids, upload_path, store_dir)
        id_raises = needed_raises(found.highest, await counters.next_ids())
    rows = await _rows(session)
    guide_rows = await _guide_rows(session)
    referenced = {rel for rel in (_relative(file_path, upload_path) for _, file_path, _ in rows) if rel}
    stored_names = {stored for _, _, stored in rows}
    ids = {media_id for media_id, _, _ in rows}
    # never move a file a row names by its unique stored name, wherever its path says it is
    orphan_files = sorted(rel for rel in files if rel not in referenced and PurePosixPath(rel).name not in stored_names)
    returned, missing, guide_named, missing_guides = await asyncio.to_thread(_classify_rows, upload_path, rows, guide_rows)
    packages: tuple[str, ...] = ()
    named: set[str] = set()
    packages_missing = 0
    if store_dir is not None:
        named = {Path(d).as_posix() for d in (await session.exec(
            select(UserCertificate.files_dir).where(col(UserCertificate.files_dir).is_not(None)))).all()
            if d is not None}       # every row the query selects has one
        if await asyncio.to_thread(store_dir.is_dir):
            packages = tuple(_packages(store_dir, named, now))
        packages_missing = await asyncio.to_thread(_packages_missing, store_dir, named)
    absent = () if allow_missing_files else _absent_files(
        upload_path, store_dir, len(rows), len(missing), len(guide_rows), len(missing_guides), len(named),
        packages_missing)
    return ReconcileReport(orphan_files=tuple(orphan_files),
                           stale_derived=tuple(rel for rel, media_id in derived if media_id not in ids),
                           returned_originals=tuple(returned), missing_originals=tuple(missing),
                           orphan_packages=packages,
                           orphan_guide_files=_guide_orphans(guide_files, guide_rows, guide_named),
                           missing_guide_files=tuple(missing_guides), id_raises=id_raises,
                           unreadable_folders=tuple(found.unreadable),
                           blocked=(*blocks(found, id_raises or (), allow_large_id_jump, allow_unreadable),
                                    *absent))


def _make_parents(path: Path, mode: Optional[int]) -> None:
    """The missing folders above path; with a mode each folder made here gets it, whatever the umask"""
    if mode is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        return
    missing = []
    for parent in path.parents:
        if parent.exists():
            break
        missing.append(parent)
    for folder in reversed(missing):
        try:
            folder.mkdir(mode=mode)
        except FileExistsError:     # made meanwhile (an upload): its mode is the store's
            continue
        os.chmod(folder, mode)      # the umask may have narrowed the mode given to mkdir()


def _move(src: Path, dst: Path, failed: list, label: str, dir_mode: Optional[int] = None) -> bool:
    try:
        if dst.exists():
            raise FileExistsError(str(dst))
        _make_parents(dst, dir_mode)
        os.replace(src, dst)
        return True
    except OSError as exc:
        _logger.error(f"Reconcile: {label} not moved ({type(exc).__name__}: {exc})")
        failed.append(label)
        return False


def _guide_entry_old(path: Path, now: datetime) -> bool:
    """An entry of orphan_guide_files checked again at apply: a file with its folder old; a .tmp- folder old with
    everything in it; a guide's or file's folder old with everything in it and still holding only our names"""
    if path.is_file():
        return _old(path, now) and _old(path.parent, now)
    if not path.is_dir() or not _old_tree(path, now):
        return False
    return path.name.startswith(TEMP_PREFIX) or _only_ours(path)


def apply_reconcile(report: ReconcileReport, upload_path: Path, store_dir: Optional[Path],
                    now: datetime) -> ReconcileReport:
    """Do what report found (each path checked again); the report of what was done"""
    stamp = _stamp(now)
    failed: list[str] = []
    moved = [rel for rel in report.orphan_files
             if (upload_path / rel).is_file() and _old(upload_path / rel, now)
             and _move(upload_path / rel, upload_path / ORPHANED_DIR / stamp / rel, failed, rel)]
    guides = []
    for rel in report.orphan_guide_files:      # each checked again: an upload may have started since the plan
        path = upload_path / rel
        if _guide_entry_old(path, now) and _move(path, upload_path / ORPHANED_DIR / stamp / rel, failed, rel):
            guides.append(rel)
    deleted = []
    for rel in report.stale_derived:
        path = upload_path / rel
        try:
            if not _old(path, now):
                continue
            shutil.rmtree(path) if path.is_dir() else path.unlink()
            deleted.append(rel)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _logger.error(f"Reconcile: {rel} not deleted ({type(exc).__name__}: {exc})")
            failed.append(rel)
    returned = []
    for rel in report.returned_originals:
        original = Path(*Path(rel).parts[2:])          # _orphaned/<stamp>/<the row's path>
        # the folders a guide file needs are made as the store makes them (0750); a media original's as before
        mode = GUIDE_DIR_MODE if original.parts[0] == GUIDES_DIR else None
        if _move(upload_path / rel, upload_path / original, failed, rel, dir_mode=mode):
            returned.append(rel)
    packages = []
    if store_dir is not None:
        quarantine = store_dir / QUARANTINE_DIR / stamp
        for key in report.orphan_packages:
            if (store_dir / key).is_dir():
                quarantine.mkdir(mode=0o700, parents=True, exist_ok=True)
                if _move(store_dir / key, quarantine / key, failed, key):
                    packages.append(key)
    for rel in (*moved, *guides):
        _logger.info(f"Reconcile: moved {rel} to {ORPHANED_DIR}/{stamp}/")
    for key in packages:
        _logger.info(f"Reconcile: quarantined certificate package {key}")
    return ReconcileReport(orphan_files=tuple(moved), stale_derived=tuple(deleted), returned_originals=tuple(returned),
                           missing_originals=report.missing_originals, orphan_packages=tuple(packages),
                           failed=tuple(failed), orphan_guide_files=tuple(guides),
                           missing_guide_files=report.missing_guide_files, id_raises=report.id_raises,
                           unreadable_folders=report.unreadable_folders)
