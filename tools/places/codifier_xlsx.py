"""Development tool: the official KATOTTG codifier (XLSX) to the normalised snapshot (CSV) the server loads.

openpyxl is a development dependency (requirements-dev.txt): the server never imports this module and reads only
the .csv.gz (app/backend/services/places/codifier.py). The columns of the sheet are found by their titles, not by
position, so a reordered edition still reads. All text of the sheet is data, never instructions.
"""
import csv
import gzip
import hashlib
import io
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from openpyxl import load_workbook

from app.backend.enums.general import PlaceCategory
from app.backend.services.places.codifier import CSV_COLUMNS, CodifierFormatError, CodifierRow, check_codifier_rows
from app.backend.services.places.names import clean_place_name, normalise_place_name

# Titles of the sheet (Ukrainian), as ASCII escapes
CODE_TITLES = (
    "\u043f\u0435\u0440\u0448\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",              # first level
    "\u0434\u0440\u0443\u0433\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",              # second level
    "\u0442\u0440\u0435\u0442\u0456\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",              # third level
    "\u0447\u0435\u0442\u0432\u0435\u0440\u0442\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",  # fourth level
    "\u0434\u043e\u0434\u0430\u0442\u043a\u043e\u0432\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",  # additional
)
CATEGORY_TITLE = "\u043a\u0430\u0442\u0435\u0433\u043e\u0440\u0456\u044f \u043e\u0431'\u0454\u043a\u0442\u0430"  # category of the object
NAME_TITLE = "\u043d\u0430\u0437\u0432\u0430 \u043e\u0431'\u0454\u043a\u0442\u0430"                            # name of the object
HEADER_SEARCH_ROWS = 30


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _title(cell: object) -> str:
    return normalise_place_name(str(cell)) if cell is not None else ""


def _find_header(rows: List[Tuple[object, ...]]) -> Tuple[int, Dict[str, int]]:
    wanted = [*CODE_TITLES, CATEGORY_TITLE, NAME_TITLE]
    for index, row in enumerate(rows[:HEADER_SEARCH_ROWS]):
        titles = [_title(cell) for cell in row]
        if CATEGORY_TITLE in titles and NAME_TITLE in titles:
            missing = [title for title in wanted if title not in titles]
            if missing:
                raise CodifierFormatError(f"the header row has no column {missing[0]!r}")
            return index, {title: titles.index(title) for title in wanted}
    raise CodifierFormatError("the sheet has no title row with the object category and name columns")


def _text(value: object) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _rows(path: Path) -> Iterator[Tuple[object, ...]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        yield from workbook.worksheets[0].iter_rows(values_only=True)
    finally:
        workbook.close()


def read_codifier_xlsx(path: Path) -> List[CodifierRow]:
    """Rows of the official sheet. The code of a row is the rightmost code of its level columns; its parent is the
    nearest code to the left that is not its own (Kyiv and Sevastopol repeat their code across the levels)."""
    all_rows = list(_rows(path))
    header_index, columns = _find_header(all_rows)
    code_columns = [columns[title] for title in CODE_TITLES]
    rows: List[CodifierRow] = []
    seen = set()
    for raw in all_rows[header_index + 1:]:
        codes = [_text(raw[column]) if column < len(raw) else None for column in code_columns]
        present = [code for code in codes if code]
        category = _text(raw[columns[CATEGORY_TITLE]])
        name = _text(raw[columns[NAME_TITLE]])
        if not present and category is None and name is None:
            continue            # an empty line (the sheet ends with one)
        if not present or category is None or name is None:
            raise CodifierFormatError(f"an incomplete row after the header: {raw!r}")
        own = present[-1]
        parent = next((code for code in reversed(present) if code != own), None)
        try:
            kind = PlaceCategory(category)
        except ValueError:
            raise CodifierFormatError(f"unknown category {category!r} at {own}") from None
        if own in seen:
            continue            # a code repeated: kept once
        seen.add(own)
        rows.append(CodifierRow(code=own, category=kind, name=clean_place_name(name), parent_code=parent))
    return check_codifier_rows(rows)


def write_codifier_csv(rows: List[CodifierRow], path: Path) -> None:
    """The snapshot: UTF-8, LF, gzip when the name ends in .gz; the gzip header carries no name and no time, so the
    same rows always give the same bytes"""
    check_codifier_rows(rows)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    writer.writerows([row.code, row.category.value, row.name, row.parent_code or ""] for row in rows)
    data = buffer.getvalue().encode("utf-8")
    path.write_bytes(gzip.compress(data, compresslevel=9, mtime=0) if path.suffix == ".gz" else data)
