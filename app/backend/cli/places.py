"""Places dictionary commands (the KATOTTG codifier).

    python -m app.backend.cli.places import <file.csv.gz> --order <number> --date <YYYY-MM-DD> [--dry-run]
        [--allow-archive N] [--allow-older]
    python -m app.backend.cli.places import --abandon <edition id>
    python -m app.backend.cli.places coordinates <file.csv.gz> [--dry-run]
    python -m app.backend.cli.places match-posts [--apply] [--report out.csv]
    python -m app.backend.cli.places status

import loads a normalised snapshot (columns code, category, name, parent_code; data/places/ holds the one the image
ships): new codes are added, a changed name, category or parent is updated in place (ids and the posts bound to them
stay), a code missing from the edition is archived, a code that is back is restored, places added by hand are left as
they are. The same file twice is a no-op. Exit 2: nothing was written because the file is refused (a truncated
edition that would archive more than max(50, 1 percent) of the places or an oblast, an edition older than the latest
loaded one, another edition left half loaded: --abandon it or load its file again); --allow-archive N (N at least the
number --dry-run prints) and --allow-older state that the file is right. Exit 3: another import holds the edition. --dry-run prints the same numbers and writes nothing. Safe while the API
runs (batched transactions). The official XLSX is converted on a development machine (tools/places/): the server
reads only the snapshot. Run in the api container (DEPLOYMENT.md, "Places").

match-posts binds the posts that only carry the region and city typed before places existed (no place yet) to a
settlement (or special city, Kyiv and Sevastopol): a post is bound only when its normalised city (a leading settlement type such
as "m." or "smt" in Ukrainian is dropped) equals the name of exactly one settlement whose oblast name contains the
normalised region, or of a special city whose name the region is empty or starts with. Several candidates, none, or a post without region or city are not guessed: they go
into the --report CSV (columns post_id, post_name, post_code, region, city, status, place_id, candidates, note) for the owner.
Without --apply nothing is written (a dry run). Every bind is its own transaction with a post.update audit row
(via match_posts); a second run finds nothing left to bind. Safe while the API runs.

coordinates sets the latitude and longitude of the settlements and city districts a file lists (columns code,
latitude, longitude, data/places/coordinates-*.csv.gz) and leaves every other place as it is.
"""
import argparse
import asyncio
import csv
import hashlib
import sys
from datetime import date
from pathlib import Path
from typing import List, Optional

from sqlalchemy import func
from sqlmodel import col, select

from app.backend.models.place import Place, PlaceEdition
from app.backend.services.places.codifier import CodifierFormatError, read_codifier_csv
from app.backend.services.places.coordinates import (
    CoordinateCounts,
    CoordinatesFormatError,
    merge_coordinates,
    read_coordinates_csv,
)
from app.backend.services.places.importer import (
    EditionBusyError,
    EditionCounts,
    ImportRefusedError,
    abandon_edition,
    import_edition,
)
from app.backend.services.places.matcher import MatchCounts, PostMatch, match_posts


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def report_lines(counts: EditionCounts) -> List[str]:
    """The lines the import command prints"""
    if counts.already_loaded:
        return ["already loaded: this file was loaded before, nothing changed"]
    lines = ["dry run: nothing written"] if counts.dry_run else []
    lines.append(f"added: {counts.added}, renamed: {counts.renamed}, moved: {counts.moved}, "
                 f"recategorised: {counts.recategorised}, archived: {counts.archived}, restored: {counts.restored}, "
                 f"unchanged: {counts.unchanged}")
    if counts.refusal is not None:
        lines.append(f"refused: {counts.refusal}")
    return lines


async def import_file(path: Path, order_number: str, edition_date: date, dry_run: bool,
                      allow_archive: Optional[int] = None, allow_older: bool = False) -> int:
    from app.backend.database import close_db, get_session_maker

    try:
        rows = read_codifier_csv(path)
    except CodifierFormatError as exc:
        print(f"not a codifier snapshot: {exc}", file=sys.stderr)
        return 2
    session_maker = await get_session_maker()
    try:
        counts = await import_edition(session_maker, rows, order_number=order_number, edition_date=edition_date,
                                      file_name=path.name, file_sha256=file_sha256(path), dry_run=dry_run,
                                      allow_archive=allow_archive, allow_older=allow_older)
    except ImportRefusedError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except EditionBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    finally:
        await close_db()
    for line in report_lines(counts):
        print(line)
    return 2 if counts.refusal is not None else 0


async def abandon(edition_id: int) -> int:
    from app.backend.database import close_db, get_session_maker

    session_maker = await get_session_maker()
    try:
        done = await abandon_edition(session_maker, edition_id)
    finally:
        await close_db()
    if not done:
        print(f"edition {edition_id} is not pending, or a run holds it", file=sys.stderr)
        return 3
    print(f"edition {edition_id} given up: the places it wrote stay, the next edition corrects them")
    return 0


def coordinate_lines(counts: CoordinateCounts, dry_run: bool) -> List[str]:
    lines = ["dry run: nothing written"] if dry_run else []
    lines.append(f"updated: {counts.updated}, unchanged: {counts.unchanged}, unknown codes: {counts.unknown}, "
                 f"ignored (no coordinates at that level): {counts.ignored}")
    return lines


async def load_coordinates(path: Path, dry_run: bool) -> int:
    from app.backend.database import close_db, get_session_maker

    try:
        rows = read_coordinates_csv(path)
    except CoordinatesFormatError as exc:
        print(f"not a coordinates file: {exc}", file=sys.stderr)
        return 2
    session_maker = await get_session_maker()
    try:
        counts = await merge_coordinates(session_maker, rows, path.name, dry_run)
    finally:
        await close_db()
    for line in coordinate_lines(counts, dry_run):
        print(line)
    return 0


REPORT_COLUMNS = ["post_id", "post_name", "post_code", "region", "city", "status", "place_id", "candidates", "note"]


def write_report(path: Path, plan: List[PostMatch]) -> None:
    """The posts not matched (and, with the matched ones, what a run binds) as CSV, one row per post"""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(REPORT_COLUMNS)
        for match in plan:
            writer.writerow([match.post_id, match.post_name, match.post_code, match.region or "", match.city or "",
                             match.status.value, match.place_id or "", match.candidates, match.note])


def match_lines(counts: MatchCounts, apply: bool) -> List[str]:
    lines = [] if apply else ["dry run: nothing written (--apply binds the matched posts)"]
    lines.append(f"matched: {counts.matched}, bound: {counts.bound}, changed meanwhile: {counts.skipped}, "
                 f"ambiguous: {counts.ambiguous}, unknown: {counts.unknown}, no region or city: {counts.no_text}")
    return lines


async def match_posts_command(apply: bool, report: Optional[Path]) -> int:
    from app.backend.database import close_db, get_session_maker

    session_maker = await get_session_maker()
    try:
        result = await match_posts(session_maker, apply)
    finally:
        await close_db()
    if report is not None:
        write_report(report, result.plan)
    for line in match_lines(result.counts, apply):
        print(line)
    return 0


async def status() -> int:
    from app.backend.database import close_db, get_session_maker

    session_maker = await get_session_maker()
    try:
        async with session_maker() as session:
            editions = (await session.exec(select(PlaceEdition).order_by(col(PlaceEdition.id)))).all()
            levels = (await session.exec(select(Place.level, Place.is_deleted, func.count())
                                         .group_by(col(Place.level), col(Place.is_deleted)))).all()
            located = (await session.exec(select(func.count()).select_from(Place)
                                          .where(col(Place.latitude).is_not(None)))).one()
            await session.commit()
    finally:
        await close_db()
    if not editions:
        print("no edition loaded")
    for edition in editions:
        print(f"edition {edition.id}: order {edition.order_number}, date {edition.edition_date.isoformat()}, "
              f"file {edition.file_name}, loaded {edition.loaded_at:%Y-%m-%d %H:%M}, counts {edition.counts}")
    for level, archived, total in sorted(levels):
        print(f"{level}{' (archived)' if archived else ''}: {total}")
    print(f"with coordinates: {located}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Places dictionary commands")
    sub = parser.add_subparsers(dest="command", required=True)

    load = sub.add_parser("import", help="load an edition of the codifier from a .csv.gz snapshot")
    load.add_argument("file", type=Path, nargs="?")
    load.add_argument("--order", help="the number of the ministry's order of the edition")
    load.add_argument("--date", type=date.fromisoformat, help="the date of the edition, YYYY-MM-DD")
    load.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    load.add_argument("--allow-archive", type=int, default=None, metavar="N",
                      help="accept an edition that archives that many places (at least the dry run's number)")
    load.add_argument("--allow-older", action="store_true", help="accept an edition dated before the latest loaded one")
    load.add_argument("--abandon", type=int, default=None, metavar="ID", help="give up a half loaded edition")

    located = sub.add_parser("coordinates", help="set the coordinates of settlements from a .csv.gz file")
    located.add_argument("file", type=Path)
    located.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")

    matching = sub.add_parser("match-posts", help="bind posts that only have region and city text to a settlement")
    matching.add_argument("--apply", action="store_true", help="write the binds (default: a dry run)")
    matching.add_argument("--report", type=Path, default=None, metavar="FILE", help="write every post's decision as CSV")

    sub.add_parser("status", help="the loaded editions and the number of places per level")

    args = parser.parse_args(argv)
    if args.command == "import":
        if args.abandon is not None:
            return asyncio.run(abandon(args.abandon))
        if args.file is None or args.order is None or args.date is None:
            parser.error("import needs a file, --order and --date (or --abandon ID)")
        return asyncio.run(import_file(args.file, args.order, args.date, args.dry_run, args.allow_archive,
                                       args.allow_older))
    if args.command == "coordinates":
        return asyncio.run(load_coordinates(args.file, args.dry_run))
    if args.command == "match-posts":
        return asyncio.run(match_posts_command(args.apply, args.report))
    if args.command == "status":
        return asyncio.run(status())
    return 1


if __name__ == "__main__":
    sys.exit(main())
