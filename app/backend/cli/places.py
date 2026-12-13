"""Places dictionary commands (the KATOTTG codifier).

    python -m app.backend.cli.places import <file.csv.gz> --order <number> --date <YYYY-MM-DD> [--dry-run]
    python -m app.backend.cli.places status

import loads a normalised snapshot (columns code, category, name, parent_code; data/places/ holds the one the image
ships): new codes are added, a changed name, category or parent is updated in place (ids and the posts bound to them
stay), a code missing from the edition is archived, a code that is back is restored, places added by hand are left as
they are. The same file twice is a no-op. --dry-run prints the same numbers and writes nothing. Safe while the API
runs (batched transactions). The official XLSX is converted on a development machine (tools/places/): the server
reads only the snapshot. Run in the api container (DEPLOYMENT.md, "Places").
"""
import argparse
import asyncio
import hashlib
import sys
from datetime import date
from pathlib import Path
from typing import List, Optional

from sqlalchemy import func
from sqlmodel import col, select

from app.backend.models.place import Place, PlaceEdition
from app.backend.services.places.codifier import CodifierFormatError, read_codifier_csv
from app.backend.services.places.importer import EditionBusyError, EditionCounts, import_edition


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
    return lines


async def import_file(path: Path, order_number: str, edition_date: date, dry_run: bool) -> int:
    from app.backend.database import close_db, get_session_maker

    try:
        rows = read_codifier_csv(path)
    except CodifierFormatError as exc:
        print(f"not a codifier snapshot: {exc}", file=sys.stderr)
        return 2
    session_maker = await get_session_maker()
    try:
        counts = await import_edition(session_maker, rows, order_number=order_number, edition_date=edition_date,
                                      file_name=path.name, file_sha256=file_sha256(path), dry_run=dry_run)
    except EditionBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    finally:
        await close_db()
    for line in report_lines(counts):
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
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Places dictionary commands")
    sub = parser.add_subparsers(dest="command", required=True)

    load = sub.add_parser("import", help="load an edition of the codifier from a .csv.gz snapshot")
    load.add_argument("file", type=Path)
    load.add_argument("--order", required=True, help="the number of the ministry's order of the edition")
    load.add_argument("--date", required=True, type=date.fromisoformat, help="the date of the edition, YYYY-MM-DD")
    load.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")

    sub.add_parser("status", help="the loaded editions and the number of places per level")

    args = parser.parse_args(argv)
    if args.command == "import":
        return asyncio.run(import_file(args.file, args.order, args.date, args.dry_run))
    if args.command == "status":
        return asyncio.run(status())
    return 1


if __name__ == "__main__":
    sys.exit(main())
