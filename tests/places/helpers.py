"""Helpers of the places tests: the small codifier of tests/fixtures/places and its XLSX form"""
import hashlib
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from openpyxl import Workbook
from sqlmodel import col, select

from app.backend.enums.general import PlaceCategory
from app.backend.models.place import Place
from app.backend.services.places.codifier import CodifierRow, read_codifier_csv
from app.backend.services.places.importer import import_edition
from tests.paths import PLACES_FIXTURES

SMALL_CSV = PLACES_FIXTURES / "codifier-small.csv"
# The codes the tests talk about (the names are in the fixture)
VINNYTSIA_OBLAST = "UA05000000000010236"
VINNYTSIA_RAION = "UA05020000000010002"
VINNYTSIA_HROMADA = "UA05020010000012345"
VINNYTSIA_CITY = "UA05020010010011111"
KAMIANKA_TYPOGRAPHIC = "UA05020010020022222"       # U+2019 and a trailing space in the codifier
IVANIVKA_HROMADA = "UA05020020000033333"
KAMIANKA_ASCII = "UA05020020010044444"            # the same name under another hromada
NOVE_SELYSHCHE = "UA05020020020055555"
LVIV_OBLAST = "UA46000000000026241"
LVIV_HROMADA = "UA46060010000012346"
LVIV_CITY = "UA46060010010023457"
LVIV_DISTRICT = "UA46060010010034568"
LVIV_VILLAGE = "UA46060010020056780"
VYNNYKY_HROMADA = "UA46060020000067891"
VYNNYKY_VILLAGE = "UA46060020010078902"
KYIV = "UA80000000000093317"
KYIV_DISTRICT = "UA80000000000113421"
SMALL_COUNTS = {"O": 2, "K": 1, "P": 2, "H": 4, "B": 4, "M": 2, "X": 1, "C": 4}


def small_rows() -> List[CodifierRow]:
    return read_codifier_csv(SMALL_CSV)


def second_edition(rows: List[CodifierRow]) -> List[CodifierRow]:
    """Edition 2 of the small codifier: a rename (Lviv district), a move (Rudne to the Lviv hromada), a recategorised
    village (Kamianka, typographic: village to selyshche), a vanished code (Kamianka, ASCII) and a new village"""
    out: List[CodifierRow] = []
    for row in rows:
        if row.code == KAMIANKA_ASCII:
            continue
        if row.code == LVIV_DISTRICT:
            row = replace(row, name="Halytskyi renamed")
        elif row.code == VYNNYKY_VILLAGE:
            row = replace(row, parent_code=LVIV_HROMADA)
        elif row.code == KAMIANKA_TYPOGRAPHIC:
            row = replace(row, category=PlaceCategory.URBAN_SETTLEMENT)
        out.append(row)
    out.append(CodifierRow(code="UA05020020030066666", category=PlaceCategory.VILLAGE, name="New village",
                           parent_code=IVANIVKA_HROMADA))
    return out


def third_edition(rows: List[CodifierRow]) -> List[CodifierRow]:
    """Edition 3 = edition 2 with the vanished code back (appended: a parent comes before its children)"""
    original = {row.code: row for row in small_rows()}
    return [*rows, original[KAMIANKA_ASCII]]


TITLES = ("\u041f\u0435\u0440\u0448\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",
          "\u0414\u0440\u0443\u0433\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",
          "\u0422\u0440\u0435\u0442\u0456\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",
          "\u0427\u0435\u0442\u0432\u0435\u0440\u0442\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",
          "\u0414\u043e\u0434\u0430\u0442\u043a\u043e\u0432\u0438\u0439 \u0440\u0456\u0432\u0435\u043d\u044c",
          "\u041a\u0430\u0442\u0435\u0433\u043e\u0440\u0456\u044f \u043e\u0431\u2019\u0454\u043a\u0442\u0430",
          "\u041d\u0430\u0437\u0432\u0430 \u043e\u0431\u2019\u0454\u043a\u0442\u0430")


def write_small_xlsx(rows: List[CodifierRow], path: Path, with_header: bool = True,
                     column_order: Optional[Sequence[int]] = None, drop_title: Optional[int] = None) -> None:
    """The rows in the layout of the official sheet: three lines of text, the title row, one line per object with
    the chain of its codes (a city district of Kyiv repeats Kyiv in the first four levels), a trailing empty line"""
    by_code: Dict[str, CodifierRow] = {row.code: row for row in rows}
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    order = list(column_order) if column_order is not None else list(range(7))

    def put(cells: List[object]) -> None:
        sheet.append([cells[index] for index in order])

    put([None] * 5 + ["Approved by an order (synthetic test sheet)", None])
    sheet.append([])
    sheet.append(["Codifier of administrative units"])
    if with_header:
        titles: List[object] = list(TITLES)
        if drop_title is not None:
            titles[drop_title] = None
        put(titles)
    for row in rows:
        chain = [row.code]
        parent = row.parent_code
        while parent is not None:
            chain.insert(0, parent)
            parent = by_code[parent].parent_code
        if row.category is PlaceCategory.CITY_DISTRICT and by_code[chain[0]].category is PlaceCategory.SPECIAL_CITY:
            chain = [chain[0]] * 4 + [row.code]
        put([*chain, *([None] * (5 - len(chain))), row.category.value,
             row.name + " " if row.category is PlaceCategory.HROMADA else row.name])   # the sheet trails spaces
    put([None] * 7)
    book.save(path)


EDITION = {"order_number": "1321", "file_name": "small.csv"}
EDITION_DATE = date(2026, 7, 7)


def name_hash(name: str) -> str:
    return hashlib.sha256(name.encode("ascii")).hexdigest()


async def load_edition(session_maker, rows, name: str = "one", *, dry_run: bool = False,
                       edition_date: date = EDITION_DATE, order_number: str = EDITION["order_number"], **options):
    """Run the importer on rows as the file `name` (the hash is made from the name: one name, one file)"""
    return await import_edition(
        session_maker, rows, order_number=order_number, edition_date=edition_date,
        file_name=f"{name}.csv", file_sha256=name_hash(name), dry_run=dry_run, **options)


async def places_by_code(session_maker) -> Dict[str, Place]:
    """Every place with a code, by code"""
    async with session_maker() as session:
        rows = (await session.exec(select(Place).where(col(Place.code).is_not(None)))).all()
        await session.commit()
    return {place.code: place for place in rows if place.code is not None}


def ancestor_codes(place: Place, by_id: Dict[int, Place]) -> Dict[str, Optional[str]]:
    """The codes of a place's four ancestors, for readable assertions"""
    def code_of(place_id: Optional[int]) -> Optional[str]:
        return by_id[place_id].code if place_id is not None else None
    return {"oblast": code_of(place.oblast_id), "raion": code_of(place.raion_id),
            "hromada": code_of(place.hromada_id), "settlement": code_of(place.settlement_id)}
