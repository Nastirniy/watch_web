"""Task 1: name normalisation and the codifier readers (the CSV the server reads, the XLSX tool that makes it)"""
import gzip
from collections import Counter

import pytest

from app.backend.enums.general import PlaceCategory, PlaceLevel
from app.backend.services.places.codifier import CodifierFormatError, CodifierRow, read_codifier_csv
from app.backend.services.places.names import normalise_place_name
from tests.places.helpers import (
    KAMIANKA_ASCII,
    KAMIANKA_TYPOGRAPHIC,
    KYIV,
    KYIV_DISTRICT,
    LVIV_CITY,
    LVIV_DISTRICT,
    SMALL_COUNTS,
    VINNYTSIA_CITY,
    VINNYTSIA_HROMADA,
    small_rows,
    write_small_xlsx,
)
from tools.places.codifier_xlsx import read_codifier_xlsx, write_codifier_csv

KAMIANKA = "\u043a\u0430\u043c'\u044f\u043d\u043a\u0430"


def test_normalisation_makes_every_apostrophe_form_and_spacing_equal():
    typed = ["\u041a\u0430\u043c\u2019\u044f\u043d\u043a\u0430 ",      # U+2019 and a trailing space
             "\u041a\u0410\u041c'\u042f\u041d\u041a\u0410",             # ASCII apostrophe, upper case
             "\u043a\u0430\u043c\u02bc\u044f\u043d\u043a\u0430",         # U+02BC
             "\u043a\u0430\u043c`\u044f\u043d\u043a\u0430",              # backtick
             "\u043a\u0430\u043c\u2018\u044f\u043d\u043a\u0430",         # U+2018
             "  \u043a\u0430\u043c'\u044f\u043d\u043a\u0430  "]
    assert {normalise_place_name(name) for name in typed} == {KAMIANKA}
    assert normalise_place_name("Nova   Kakhovka\t") == "nova kakhovka"
    assert normalise_place_name("\u0418\u0306") == normalise_place_name("\u0419")      # NFC
    assert normalise_place_name("Petrivka") != normalise_place_name("\u041f\u0435\u0442\u0440\u0456\u0432\u043a\u0430")


def test_the_small_codifier_reads_with_the_expected_counts_and_parents():
    rows = small_rows()
    assert Counter(row.category.value for row in rows) == SMALL_COUNTS
    assert len({row.code for row in rows}) == len(rows)
    by_code = {row.code: row for row in rows}
    assert by_code[KYIV].parent_code is None and by_code[KYIV].level is PlaceLevel.OBLAST
    assert by_code[KYIV_DISTRICT].parent_code == KYIV and by_code[KYIV_DISTRICT].level is PlaceLevel.CITY_DISTRICT
    assert by_code[LVIV_DISTRICT].parent_code == LVIV_CITY
    assert by_code[VINNYTSIA_CITY].parent_code == VINNYTSIA_HROMADA
    assert by_code[VINNYTSIA_CITY].level is PlaceLevel.SETTLEMENT
    assert by_code[KAMIANKA_TYPOGRAPHIC].name == "\u041a\u0430\u043c\u2019\u044f\u043d\u043a\u0430"   # stripped
    assert normalise_place_name(by_code[KAMIANKA_ASCII].name) == normalise_place_name(by_code[KAMIANKA_TYPOGRAPHIC].name)


def test_xlsx_to_csv_to_rows_round_trip(tmp_path):
    xlsx = tmp_path / "sheet.xlsx"
    write_small_xlsx(small_rows(), xlsx)
    from_sheet = read_codifier_xlsx(xlsx)
    assert from_sheet == small_rows()          # the sheet trails spaces and repeats Kyiv's code: the rows come out clean
    packed = tmp_path / "snapshot.csv.gz"
    write_codifier_csv(from_sheet, packed)
    assert read_codifier_csv(packed) == from_sheet
    first = packed.read_bytes()
    write_codifier_csv(from_sheet, packed)
    assert packed.read_bytes() == first, "the same rows give the same bytes"
    assert gzip.decompress(first).startswith(b"code,category,name,parent_code\n")


def test_a_sheet_without_the_title_row_is_refused(tmp_path):
    xlsx = tmp_path / "sheet.xlsx"
    write_small_xlsx(small_rows(), xlsx, with_header=False)
    with pytest.raises(CodifierFormatError):
        read_codifier_xlsx(xlsx)


def test_the_title_row_decides_the_columns_not_their_place(tmp_path):
    xlsx = tmp_path / "sheet.xlsx"
    write_small_xlsx(small_rows(), xlsx, column_order=[6, 5, 4, 3, 2, 1, 0])      # every column the other way round
    assert read_codifier_xlsx(xlsx) == small_rows_as_the_sheet_reads_them()


def test_a_sheet_with_a_title_missing_is_refused(tmp_path):
    for dropped in range(7):
        xlsx = tmp_path / f"sheet{dropped}.xlsx"
        write_small_xlsx(small_rows(), xlsx, drop_title=dropped)
        with pytest.raises(CodifierFormatError):
            read_codifier_xlsx(xlsx)


def test_a_municipality_may_sit_directly_under_an_oblast(tmp_path):
    """Pripyat and Chornobyl: the second and third level of the chain are empty (a city of oblast significance
    without a raion and a hromada in the sheet)"""
    rows = [CodifierRow(code="UA32000000000030001", category=PlaceCategory.OBLAST, name="Test oblast",
                        parent_code=None),
            CodifierRow(code="UA32000000000090002", category=PlaceCategory.CITY, name="Test city",
                        parent_code="UA32000000000030001")]
    xlsx = tmp_path / "sheet.xlsx"
    write_small_xlsx(rows, xlsx)
    assert read_codifier_xlsx(xlsx) == rows
    packed = tmp_path / "snapshot.csv.gz"
    write_codifier_csv(rows, packed)
    assert read_codifier_csv(packed) == rows


def small_rows_as_the_sheet_reads_them():
    from tests.places.helpers import small_rows as rows
    return rows()


def test_a_csv_with_a_broken_row_is_refused(tmp_path):
    good = CodifierRow(code="UA05000000000010236", category=PlaceCategory.OBLAST, name="X", parent_code=None)
    for rows in (
        [good, good],                                                                    # a code twice
        [CodifierRow(code="UA1", category=PlaceCategory.OBLAST, name="X", parent_code=None)],   # not a code
        [CodifierRow(code="UA05020000000010002", category=PlaceCategory.RAION, name="X",
                     parent_code="UA05000000000010236")],                               # the parent is not a row
    ):
        with pytest.raises(CodifierFormatError):
            write_codifier_csv(rows, tmp_path / "x.csv")
    wrong = tmp_path / "wrong.csv"
    wrong.write_text("code,name\nUA05000000000010236,X\n", encoding="utf-8")
    with pytest.raises(CodifierFormatError):
        read_codifier_csv(wrong)
