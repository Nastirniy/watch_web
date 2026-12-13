"""Task 4: the bundled snapshot and the coordinates file (data/places) match what SOURCES.md says"""
import csv
import hashlib
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict

from sqlalchemy import func
from sqlmodel import col, select

from app.backend.models.place import Place
from app.backend.services.places.codifier import read_codifier_csv
from app.backend.services.places.coordinates import read_coordinates_csv
from app.backend.services.places.names import normalise_place_name
from tests.paths import PLACES_DATA
from tests.places.helpers import load_edition

SNAPSHOT = PLACES_DATA / "katottg-2026-07-07.csv.gz"
SOURCES = PLACES_DATA / "SOURCES.md"
# Measured on the edition of 07.07.2026 (order No. 1321): the plan expected the same 31,744 rows
SNAPSHOT_COUNTS = {"O": 25, "K": 2, "P": 136, "H": 1772, "B": 108, "M": 461, "X": 1979, "C": 27261}
SETTLEMENT_CATEGORIES = {"M", "X", "C"}


def recorded_hashes() -> Dict[str, str]:
    """file name -> sha256 as SOURCES.md lines `sha256 <file>: <hex>` state it"""
    return dict(re.findall(r"^sha256 (\S+): ([0-9a-f]{64})$", SOURCES.read_text(encoding="ascii"), re.M))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_snapshot_parses_and_matches_its_manifest():
    rows = read_codifier_csv(SNAPSHOT)
    assert len(rows) == sum(SNAPSHOT_COUNTS.values()) == 31744
    assert Counter(row.category.value for row in rows) == SNAPSHOT_COUNTS
    assert recorded_hashes()[SNAPSHOT.name] == sha256(SNAPSHOT)
    assert "kodifikator-07-07.xlsx" in recorded_hashes(), "the official file's hash is recorded too"
    assert all(row.name == row.name.strip() and row.name for row in rows)


def test_every_data_file_is_in_the_manifest_and_ascii_sources_say_where_it_came_from():
    text = SOURCES.read_text(encoding="ascii")        # ASCII: a non-ASCII character raises
    for file in PLACES_DATA.glob("*.csv.gz"):
        assert recorded_hashes()[file.name] == sha256(file), file.name
    for needed in ("https://mindev.gov.ua/", "1321", "CC BY 4.0", "CC0", "Wikidata"):
        assert needed in text


def test_coordinates_only_on_settlements():
    snapshot = {row.code: row for row in read_codifier_csv(SNAPSHOT)}
    files = sorted(PLACES_DATA.glob("coordinates-*.csv.gz"))
    assert len(files) == 1
    coordinates = read_coordinates_csv(files[0])
    assert coordinates, "the file is not empty"
    assert len({row.code for row in coordinates}) == len(coordinates)
    for row in coordinates:
        assert row.code in snapshot, row.code
        assert snapshot[row.code].category.value in SETTLEMENT_CATEGORIES | {"B"}, row.code
    # known cities by their real codes: Lviv, Vinnytsia, Kharkiv
    by_code = {row.code: row for row in coordinates}
    for code, latitude, longitude in (("UA46060250010015970", 49.84, 24.03), ("UA05020030010063857", 49.23, 28.47),
                                      ("UA63120270010096107", 49.99, 36.23)):
        assert abs(float(by_code[code].latitude) - latitude) < 0.1, code
        assert abs(float(by_code[code].longitude) - longitude) < 0.1, code


def test_every_district_of_kyiv_has_a_coordinate_and_every_link_is_a_place_with_one():
    """The nine districts without P9435 in Wikidata are linked by hand (wikidata-links.csv, owner 2026-12-13)"""
    snapshot = {row.code: row for row in read_codifier_csv(SNAPSHOT)}
    coordinates = {row.code for row in read_coordinates_csv(sorted(PLACES_DATA.glob("coordinates-*.csv.gz"))[0])}
    kyiv_districts = {code for code, row in snapshot.items() if row.category.value == "B" and code.startswith("UA80")}
    assert len(kyiv_districts) == 10 and kyiv_districts <= coordinates
    with (PLACES_DATA / "wikidata-links.csv").open(encoding="ascii", newline="") as handle:
        linked = [record["code"] for record in csv.DictReader(handle)]
    assert len(linked) == len(set(linked)) == 9
    for code in linked:
        assert snapshot[code].category.value == "B" and code in coordinates, code


def test_the_codifier_has_same_named_settlements_under_one_hromada():
    """Measured (R4): a unique index over codifier rows would refuse the real data, so manual names are unique
    through the nullable manual_key and codifier rows have none"""
    groups = defaultdict(int)
    for row in read_codifier_csv(SNAPSHOT):
        if row.category.value in SETTLEMENT_CATEGORIES:
            groups[(row.parent_code, normalise_place_name(row.name))] += 1
    assert sum(1 for number in groups.values() if number > 1) == 117


async def test_the_snapshot_loads_into_the_tree(session_maker):
    counts = await load_edition(session_maker, read_codifier_csv(SNAPSHOT))
    assert counts.added == 31744
    async with session_maker() as session:
        levels = dict((await session.exec(select(Place.level, func.count()).group_by(col(Place.level)))).all())
        orphans = (await session.exec(select(func.count()).select_from(Place)
                                      .where(col(Place.level) != "oblast", col(Place.oblast_id).is_(None)))).one()
        await session.commit()
    assert levels == {"oblast": 27, "raion": 136, "hromada": 1772, "settlement": 29701, "city_district": 108}
    assert orphans == 0, "every place below an oblast has its oblast"
