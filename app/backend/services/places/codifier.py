"""The KATOTTG codifier as the server reads it: the normalised CSV snapshot (columns code, category, name,
parent_code, UTF-8, gzip when the file name ends in .gz).

The official XLSX is read by a development tool (tools/places/), never here: the server has no openpyxl and no
internet. A parent is always a row of the same file and comes before its children.
"""
import csv
import gzip
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, TextIO

from app.backend.enums.general import PlaceCategory, PlaceLevel
from app.backend.services.places.names import clean_place_name

CSV_COLUMNS = ("code", "category", "name", "parent_code")
CODE_LENGTH = 19
LEVEL_OF_CATEGORY: Dict[PlaceCategory, PlaceLevel] = {
    PlaceCategory.OBLAST: PlaceLevel.OBLAST,
    PlaceCategory.SPECIAL_CITY: PlaceLevel.OBLAST,
    PlaceCategory.RAION: PlaceLevel.RAION,
    PlaceCategory.HROMADA: PlaceLevel.HROMADA,
    PlaceCategory.CITY: PlaceLevel.SETTLEMENT,
    PlaceCategory.URBAN_SETTLEMENT: PlaceLevel.SETTLEMENT,
    PlaceCategory.VILLAGE: PlaceLevel.SETTLEMENT,
    PlaceCategory.CITY_DISTRICT: PlaceLevel.CITY_DISTRICT,
}


class CodifierFormatError(ValueError):
    """The file is not a codifier this tool can read (the CLI prints the message)"""


@dataclass(frozen=True)
class CodifierRow:
    code: str
    category: PlaceCategory
    name: str
    parent_code: Optional[str]

    @property
    def level(self) -> PlaceLevel:
        return LEVEL_OF_CATEGORY[self.category]


def check_codifier_rows(rows: List[CodifierRow]) -> List[CodifierRow]:
    """The rows as they are when they are consistent, else CodifierFormatError: a code is unique, has the form
    UA + 17 digits, a name is not empty, a parent comes before its children"""
    seen: Dict[str, CodifierRow] = {}
    for row in rows:
        if len(row.code) != CODE_LENGTH or not row.code.startswith("UA") or not row.code[2:].isdigit():
            raise CodifierFormatError(f"not a KATOTTG code: {row.code!r}")
        if row.code in seen:
            raise CodifierFormatError(f"code {row.code} appears twice")
        if not row.name:
            raise CodifierFormatError(f"code {row.code} has no name")
        if row.parent_code is not None and row.parent_code not in seen:
            raise CodifierFormatError(f"code {row.code}: its parent {row.parent_code} is not an earlier row")
        seen[row.code] = row
    return rows


def _open_text(path: Path) -> TextIO:
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")


def read_codifier_csv(path: Path) -> List[CodifierRow]:
    """Rows of a normalised snapshot (.csv or .csv.gz), checked"""
    rows: List[CodifierRow] = []
    with _open_text(path) as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CSV_COLUMNS:
            raise CodifierFormatError(f"the columns must be {', '.join(CSV_COLUMNS)}")
        for record in reader:
            try:
                category = PlaceCategory(record["category"])
            except ValueError as exc:
                raise CodifierFormatError(f"unknown category {record['category']!r} at {record['code']!r}") from exc
            rows.append(CodifierRow(code=record["code"], category=category, name=clean_place_name(record["name"]),
                                    parent_code=record["parent_code"] or None))
    return check_codifier_rows(rows)
