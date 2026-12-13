"""Task 4: coordinates of settlements (services/places/coordinates.py, tools/places/wikidata_coordinates.py)"""
from decimal import Decimal

import pytest
from sqlmodel import col, select

from app.backend.cli.places import coordinate_lines, load_coordinates
from app.backend.config import settings
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.place import Place
from app.backend.services.places.coordinates import (
    CoordinateCounts,
    CoordinateRow,
    CoordinatesFormatError,
    merge_coordinates,
    read_coordinates_csv,
)
from tests.places.helpers import (
    LVIV_CITY,
    LVIV_DISTRICT,
    LVIV_HROMADA,
    LVIV_OBLAST,
    LVIV_VILLAGE,
    VINNYTSIA_CITY,
    load_edition,
    small_rows,
)
from tools.places import wikidata_coordinates as tool


def row(code: str, latitude: str, longitude: str) -> CoordinateRow:
    return CoordinateRow(code=code, latitude=Decimal(latitude), longitude=Decimal(longitude))


async def located(session_maker) -> dict:
    async with session_maker() as session:
        found = (await session.exec(select(Place.code, Place.latitude, Place.longitude)
                                    .where(col(Place.latitude).is_not(None)))).all()
        await session.commit()
    return {code: (Decimal(latitude), Decimal(longitude)) for code, latitude, longitude in found}


async def test_coordinates_only_on_settlements_and_city_districts(session_maker, monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)
    await load_edition(session_maker, small_rows())
    counts = await merge_coordinates(session_maker, [
        row(LVIV_CITY, "49.839683", "24.029717"),
        row(LVIV_DISTRICT, "49.84", "24.03"),
        row(LVIV_VILLAGE, "49.9", "24.0"),
        row(LVIV_HROMADA, "49.8", "24.0"),            # a hromada: no coordinates of its own
        row(LVIV_OBLAST, "49.8", "24.0"),
        row("UA99000000000000001", "50.0", "30.0"),    # not a place of the database
    ], "coordinates.csv.gz", dry_run=False)
    assert counts == CoordinateCounts(updated=3, unchanged=0, unknown=1, ignored=2)
    assert await located(session_maker) == {
        LVIV_CITY: (Decimal("49.839683"), Decimal("24.029717")),
        LVIV_DISTRICT: (Decimal("49.840000"), Decimal("24.030000")),
        LVIV_VILLAGE: (Decimal("49.900000"), Decimal("24.000000"))}
    async with session_maker() as session:
        audit = (await session.exec(select(AuditLog).where(col(AuditLog.event) == "place.coordinates"))).all()
        events = (await session.exec(select(OutboxEvent).where(col(OutboxEvent.type) == "dictionary.changed"))).all()
        await session.commit()
    assert len(audit) == 1 and audit[0].params == {"file_name": "coordinates.csv.gz", "updated_count": 3}
    assert len(events) == 2, "the edition's event and one for the coordinates"


async def test_coordinates_merge_keeps_unlisted_values_and_a_second_run_changes_nothing(session_maker):
    await load_edition(session_maker, small_rows())
    await merge_coordinates(session_maker, [row(LVIV_CITY, "49.84", "24.03"), row(VINNYTSIA_CITY, "49.23", "28.47")],
                            "one.csv", dry_run=False)
    again = await merge_coordinates(session_maker, [row(LVIV_CITY, "49.85", "24.04")], "two.csv", dry_run=False)
    assert again.updated == 1
    assert await located(session_maker) == {LVIV_CITY: (Decimal("49.850000"), Decimal("24.040000")),
                                            VINNYTSIA_CITY: (Decimal("49.230000"), Decimal("28.470000"))}
    same = await merge_coordinates(session_maker, [row(LVIV_CITY, "49.85", "24.04")], "two.csv", dry_run=False)
    assert same == CoordinateCounts(unchanged=1)
    async with session_maker() as session:
        audits = (await session.exec(select(AuditLog).where(col(AuditLog.event) == "place.coordinates"))).all()
        await session.commit()
    assert len(audits) == 2, "a run that changed nothing writes no audit row"


async def test_a_dry_run_writes_nothing(session_maker):
    await load_edition(session_maker, small_rows())
    counts = await merge_coordinates(session_maker, [row(LVIV_CITY, "49.84", "24.03")], "x.csv", dry_run=True)
    assert counts.updated == 1 and await located(session_maker) == {}


def test_the_reader_refuses_what_is_not_a_coordinates_file(tmp_path):
    def read(text: str):
        path = tmp_path / "c.csv"
        path.write_text(text, encoding="utf-8")
        return read_coordinates_csv(path)

    assert read("code,latitude,longitude\nUA46060010010023457,49.84,24.03\n") == [row(LVIV_CITY, "49.840000", "24.030000")]
    for text in ("code,lat,lon\nUA46060010010023457,49.84,24.03\n",                    # columns
                 "code,latitude,longitude\nUA46060010010023457,north,24.03\n",         # not a number
                 "code,latitude,longitude\nUA46060010010023457,24.03,49.84\n",         # swapped: outside Ukraine
                 "code,latitude,longitude\nUA46060010010023457,49.84,24.03\n"
                 "UA46060010010023457,49.85,24.04\n"):                                  # a code twice
        with pytest.raises(CoordinatesFormatError):
            read(text)


async def test_the_command_reports_and_refuses(session_maker, monkeypatch, tmp_path, capsys):
    from app.backend import database

    async def maker():
        return session_maker

    async def close():
        return None

    monkeypatch.setattr(database, "get_session_maker", maker)
    monkeypatch.setattr(database, "close_db", close)
    await load_edition(session_maker, small_rows())
    good = tmp_path / "c.csv"
    good.write_text("code,latitude,longitude\nUA46060010010023457,49.84,24.03\n", encoding="utf-8")
    assert await load_coordinates(good, dry_run=False) == 0
    assert "updated: 1, unchanged: 0, unknown codes: 0" in capsys.readouterr().out
    bad = tmp_path / "bad.csv"
    bad.write_text("code,latitude\nUA46060010010023457,49.84\n", encoding="utf-8")
    assert await load_coordinates(bad, dry_run=False) == 2
    assert "not a coordinates file" in capsys.readouterr().err
    assert coordinate_lines(CoordinateCounts(updated=1), True)[0] == "dry run: nothing written"


# ---- the development tool (no network: the answers are made up)

WKT_ANSWER = (
    "code,coord\n"
    "UA46060010010023457,Point(24.029717 49.839683)\n"       # Lviv: longitude first in WKT
    "UA46060010010034568,Point(24.03 49.84)\n"
    "UA46060010010034568,Point(24.0302 49.8402)\n"           # a second item of the same code, close: kept
    "UA46060010020056780,Point(24.0 49.9)\n"
    "UA46060010020056780,Point(25.0 49.9)\n"                # the items disagree: dropped
    "UA46060020010078902,Point(2.35 48.85)\n"               # Paris: outside Ukraine, dropped
    "UA46000000000026241,Point(24.0 49.8)\n"                # an oblast: not a place level with coordinates
    "UA46060020000067891,not a point\n")


def test_the_tool_keeps_one_reliable_coordinate_per_settlement_code():
    from tests.places.helpers import KYIV_DISTRICT, VYNNYKY_VILLAGE
    hromadas = {LVIV_CITY: LVIV_HROMADA, LVIV_DISTRICT: LVIV_HROMADA, LVIV_VILLAGE: LVIV_HROMADA,
                VYNNYKY_VILLAGE: "UA46060020000067891", KYIV_DISTRICT: None}
    found = tool.parse_answer(WKT_ANSWER)
    assert len(found) == 7, "an answer that is no point is skipped"
    settled, disagree, outside, shared = tool.settle(found, hromadas)
    assert (disagree, outside, shared) == (1, 1, 0)
    assert settled == {LVIV_CITY: (Decimal("49.839683"), Decimal("24.029717")),
                       LVIV_DISTRICT: (Decimal("49.840000"), Decimal("24.030000"))}


def test_the_tool_drops_a_point_that_codes_of_different_hromadas_share():
    from tests.places.helpers import IVANIVKA_HROMADA, KAMIANKA_ASCII, NOVE_SELYSHCHE
    hromadas = {LVIV_CITY: LVIV_HROMADA, LVIV_DISTRICT: LVIV_HROMADA,        # the same hromada: kept
                KAMIANKA_ASCII: IVANIVKA_HROMADA, NOVE_SELYSHCHE: LVIV_HROMADA}
    found = [(LVIV_CITY, Decimal("49.84"), Decimal("24.03")), (LVIV_DISTRICT, Decimal("49.84"), Decimal("24.03")),
             (KAMIANKA_ASCII, Decimal("49.0"), Decimal("28.0")), (NOVE_SELYSHCHE, Decimal("49.0"), Decimal("28.0"))]
    settled, _, _, shared = tool.settle(found, hromadas)
    assert shared == 2 and sorted(settled) == sorted([LVIV_CITY, LVIV_DISTRICT])


def test_the_tool_file_is_read_by_the_server_and_is_the_same_bytes_every_time(tmp_path):
    settled = {LVIV_DISTRICT: (Decimal("49.84"), Decimal("24.03")), LVIV_CITY: (Decimal("49.839683"), Decimal("24.029717"))}
    path = tmp_path / "coordinates.csv.gz"
    tool.write_coordinates_csv(settled, path)
    first = path.read_bytes()
    tool.write_coordinates_csv(dict(reversed(list(settled.items()))), path)
    assert path.read_bytes() == first
    assert read_coordinates_csv(path) == [row(LVIV_CITY, "49.839683", "24.029717"),
                                          row(LVIV_DISTRICT, "49.840000", "24.030000")]


def test_the_tool_waits_and_asks_again_when_the_service_says_429(monkeypatch):
    waits = []

    class Answer:
        def __init__(self, status_code: int, text: str = "", headers: dict | None = None) -> None:
            self.status_code, self.text, self.headers = status_code, text, headers or {}

    answers = [Answer(429, headers={"Retry-After": "7"}), Answer(200, "code,coord\n")]

    def get(url, params, headers, timeout):
        assert headers["User-Agent"].startswith("watch-web-places-tool/")
        return answers.pop(0)

    monkeypatch.setattr(tool.requests, "get", get)
    monkeypatch.setattr(tool.time, "sleep", waits.append)
    assert tool.fetch("SELECT 1", 65.0) == "code,coord\n"
    assert waits == [7.0]


def test_the_tool_reads_codes_linked_by_hand_to_wikidata_items(tmp_path):
    from tests.places.helpers import KYIV_DISTRICT
    links_file = tmp_path / "links.csv"
    links_file.write_text("code,item,note\n" f"{KYIV_DISTRICT},Q2367180,\"Kyiv, a district\"\n"
                          f"{LVIV_DISTRICT},Q36036,Lviv\n", encoding="utf-8")
    links = tool.read_links(links_file)
    assert links == {"Q2367180": [KYIV_DISTRICT], "Q36036": [LVIV_DISTRICT]}
    answer = ("item,coord\n"
              "http://www.wikidata.org/entity/Q2367180,Point(30.421 50.531833333)\n"
              "http://www.wikidata.org/entity/Q999,Point(30.0 50.0)\n"        # not linked: skipped
              "http://www.wikidata.org/entity/Q36036,not a point\n")
    found = tool.parse_link_answer(answer, links)
    assert found == [(KYIV_DISTRICT, Decimal("50.531833333"), Decimal("30.421"))]
    settled, _, _, _ = tool.settle(found, {KYIV_DISTRICT: None, LVIV_DISTRICT: LVIV_HROMADA})
    assert settled == {KYIV_DISTRICT: (Decimal("50.531833"), Decimal("30.421000"))}


@pytest.mark.parametrize("content", ["code,item\nUA1,Q1\n", "code,item,note\nUA1,1,x\n",
                                     "code,item,note\nUA1,Q1,x\nUA1,Q2,y\n"])
def test_the_tool_refuses_a_bad_links_file(tmp_path, content):
    links_file = tmp_path / "links.csv"
    links_file.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        tool.read_links(links_file)
