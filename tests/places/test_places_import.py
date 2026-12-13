"""Task 3: the importer (services/places/importer.py) on the small codifier: the tree, the editions, the no-ops"""
import hashlib
from dataclasses import replace
from typing import List

import pytest
from sqlalchemy import func
from sqlmodel import col, select

from app.backend.cli.places import file_sha256, import_file, status
from app.backend.config import settings
from app.backend.enums.general import PlaceCategory
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.place import Place, PlaceEdition
from app.backend.models.post import Post
from app.backend.services.places import importer
from app.backend.services.places.codifier import CodifierFormatError, CodifierRow
from app.backend.services.places.importer import EditionCounts
from app.backend.services.places.names import normalise_place_name
from tests.places.helpers import (
    EDITION_DATE,
    IVANIVKA_HROMADA,
    KAMIANKA_ASCII,
    KAMIANKA_TYPOGRAPHIC,
    KYIV,
    KYIV_DISTRICT,
    LVIV_CITY,
    LVIV_DISTRICT,
    LVIV_HROMADA,
    LVIV_OBLAST,
    LVIV_VILLAGE,
    NOVE_SELYSHCHE,
    VINNYTSIA_CITY,
    VINNYTSIA_HROMADA,
    VINNYTSIA_OBLAST,
    VINNYTSIA_RAION,
    VYNNYKY_HROMADA,
    VYNNYKY_VILLAGE,
    ancestor_codes,
    load_edition,
    places_by_code,
    second_edition,
    small_rows,
    third_edition,
)
from tools.places.codifier_xlsx import write_codifier_csv


async def count(session_maker, model) -> int:
    async with session_maker() as session:
        total = (await session.exec(select(func.count()).select_from(model))).one()
        await session.commit()
    return total


async def audit_codes(session_maker) -> List[str]:
    async with session_maker() as session:
        rows = (await session.exec(select(AuditLog.event).where(col(AuditLog.event) == "place.import"))).all()
        await session.commit()
    return list(rows)


async def test_the_first_load_builds_the_tree(session_maker, monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)
    counts = await load_edition(session_maker, small_rows())
    assert counts == EditionCounts(added=20)
    places = await places_by_code(session_maker)
    by_id = {place.id: place for place in places.values()}
    assert len(places) == 20
    assert ancestor_codes(places[VINNYTSIA_OBLAST], by_id) == {"oblast": None, "raion": None, "hromada": None, "settlement": None}
    assert ancestor_codes(places[VINNYTSIA_RAION], by_id)["oblast"] == VINNYTSIA_OBLAST
    # a village: oblast, raion, hromada; its own level stays empty
    assert ancestor_codes(places[KAMIANKA_TYPOGRAPHIC], by_id) == {
        "oblast": VINNYTSIA_OBLAST, "raion": VINNYTSIA_RAION, "hromada": VINNYTSIA_HROMADA, "settlement": None}
    assert places[KAMIANKA_TYPOGRAPHIC].parent_id == places[VINNYTSIA_HROMADA].id
    # a city district sits under its city
    assert ancestor_codes(places[LVIV_DISTRICT], by_id) == {
        "oblast": LVIV_OBLAST, "raion": "UA46060000000042606", "hromada": LVIV_HROMADA, "settlement": LVIV_CITY}
    assert places[LVIV_DISTRICT].level == "city_district" and places[LVIV_CITY].level == "settlement"
    # Kyiv is an oblast-level place: its districts have it as oblast and nothing else
    assert places[KYIV].level == "oblast" and places[KYIV].category == "K"
    assert ancestor_codes(places[KYIV_DISTRICT], by_id) == {"oblast": KYIV, "raion": None, "hromada": None, "settlement": None}
    assert places[NOVE_SELYSHCHE].category == "X"
    # the stored name is the codifier's, trimmed; the search name folds the apostrophe
    assert places[KAMIANKA_TYPOGRAPHIC].name == "\u041a\u0430\u043c\u2019\u044f\u043d\u043a\u0430"
    assert places[KAMIANKA_TYPOGRAPHIC].name_search == places[KAMIANKA_ASCII].name_search == \
        normalise_place_name(places[KAMIANKA_ASCII].name)
    assert all(place.source == "codifier" and place.manual_key is None and not place.is_deleted for place in places.values())

    async with session_maker() as session:
        edition = (await session.exec(select(PlaceEdition))).one()
        outbox = (await session.exec(select(OutboxEvent).where(col(OutboxEvent.type) == "dictionary.changed"))).all()
        await session.commit()
    assert edition.counts == {"added": 20, "renamed": 0, "moved": 0, "recategorised": 0, "archived": 0, "restored": 0}
    assert {place.edition_id for place in places.values()} == {edition.id}
    assert len(outbox) == 1 and outbox[0].payload == '{"dictionary":"places"}', "one event for the whole load"
    assert await audit_codes(session_maker) == ["place.import"]


async def test_the_same_file_again_changes_nothing(session_maker):
    await load_edition(session_maker, small_rows())
    before = await places_by_code(session_maker)
    again = await load_edition(session_maker, small_rows())
    assert again == EditionCounts(already_loaded=True)
    assert await count(session_maker, PlaceEdition) == 1
    assert await audit_codes(session_maker) == ["place.import"]
    after = await places_by_code(session_maker)
    assert {code: place.updated_at for code, place in after.items()} == {code: place.updated_at for code, place in before.items()}


async def test_a_dry_run_counts_and_writes_nothing(session_maker):
    dry = await load_edition(session_maker, small_rows(), dry_run=True)
    assert dry == EditionCounts(added=20, dry_run=True)
    assert await count(session_maker, Place) == 0 and await count(session_maker, PlaceEdition) == 0
    assert await audit_codes(session_maker) == []
    await load_edition(session_maker, small_rows())
    changed = second_edition(small_rows())
    dry_two = await load_edition(session_maker, changed, "two", dry_run=True)
    real_two = await load_edition(session_maker, changed, "two")
    assert dry_two == replace(real_two, dry_run=True)
    assert await audit_codes(session_maker) == ["place.import", "place.import"]
    assert (await load_edition(session_maker, changed, "two", dry_run=True)).already_loaded


async def test_the_second_edition_keeps_ids_and_counts_exactly(session_maker):
    await load_edition(session_maker, small_rows())
    first = await places_by_code(session_maker)
    counts = await load_edition(session_maker, second_edition(small_rows()), "two")
    assert counts == EditionCounts(added=1, renamed=1, moved=1, recategorised=1, archived=1, restored=0, unchanged=16)
    second = await places_by_code(session_maker)
    by_id = {place.id: place for place in second.values()}
    for code, place in first.items():
        assert second[code].id == place.id, "an id never changes"
    assert second[LVIV_DISTRICT].name == "Halytskyi renamed"
    assert second[LVIV_DISTRICT].name_search == "halytskyi renamed"
    assert second[KAMIANKA_TYPOGRAPHIC].category == "X" and second[KAMIANKA_TYPOGRAPHIC].level == "settlement"
    assert second[KAMIANKA_ASCII].is_deleted is True and second[KAMIANKA_ASCII].parent_id is not None
    assert [code for code, place in second.items() if place.is_deleted] == [KAMIANKA_ASCII]
    # the moved village: new parent and the ancestors recomputed
    assert second[VYNNYKY_VILLAGE].parent_id == second[LVIV_HROMADA].id
    assert ancestor_codes(second[VYNNYKY_VILLAGE], by_id) == {
        "oblast": LVIV_OBLAST, "raion": "UA46060000000042606", "hromada": LVIV_HROMADA, "settlement": None}
    assert second["UA05020020030066666"].name == "New village"
    editions = [edition.counts for edition in await _editions(session_maker)]
    assert editions[1] == {"added": 1, "renamed": 1, "moved": 1, "recategorised": 1, "archived": 1, "restored": 0}


async def _editions(session_maker) -> List[PlaceEdition]:
    async with session_maker() as session:
        rows = (await session.exec(select(PlaceEdition).order_by(col(PlaceEdition.id)))).all()
        await session.commit()
    return list(rows)


async def test_a_code_that_comes_back_is_restored(session_maker):
    await load_edition(session_maker, small_rows())
    two = second_edition(small_rows())
    await load_edition(session_maker, two, "two")
    counts = await load_edition(session_maker, third_edition(two), "three")
    assert counts.restored == 1 and counts.archived == 0 and counts.added == 0 and counts.unchanged == 20
    places = await places_by_code(session_maker)
    assert places[KAMIANKA_ASCII].is_deleted is False


async def test_a_moved_hromada_moves_its_subtree_and_the_manual_rows_under_it(session_maker):
    rows = small_rows()
    await load_edition(session_maker, rows)
    places = await places_by_code(session_maker)
    async with session_maker() as session:       # a place added by hand under the Ivanivka hromada
        manual = Place(level="settlement", name="Hand made", name_search="hand made", source="manual",
                       manual_key=f"{places[IVANIVKA_HROMADA].id}:hand made", parent_id=places[IVANIVKA_HROMADA].id,
                       oblast_id=places[VINNYTSIA_OBLAST].id, raion_id=places[VINNYTSIA_RAION].id,
                       hromada_id=places[IVANIVKA_HROMADA].id)
        session.add(manual)
        await session.commit()
        manual_id = manual.id
    subtree = {IVANIVKA_HROMADA, KAMIANKA_ASCII, NOVE_SELYSHCHE}
    moved = [row for row in rows if row.code not in subtree]
    moved += [replace(row, parent_code="UA46060000000042606") if row.code == IVANIVKA_HROMADA else row
              for row in rows if row.code in subtree]
    counts = await load_edition(session_maker, moved, "moved")
    assert counts.moved == 1 and counts.added == 0 and counts.archived == 0
    after = await places_by_code(session_maker)
    by_id = {place.id: place for place in after.values()}
    expected = {"oblast": LVIV_OBLAST, "raion": "UA46060000000042606", "hromada": IVANIVKA_HROMADA, "settlement": None}
    assert ancestor_codes(after[NOVE_SELYSHCHE], by_id) == expected
    async with session_maker() as session:
        kept = (await session.exec(select(Place).where(col(Place.id) == manual_id))).one()
        await session.commit()
    assert (kept.name, kept.source, kept.manual_key, kept.is_deleted) == \
        ("Hand made", "manual", f"{places[IVANIVKA_HROMADA].id}:hand made", False)
    assert ancestor_codes(kept, by_id) == expected, "the manual row follows the unit it sits under"


async def test_a_bound_post_stays_bound_through_a_rename_and_shows_the_new_name(session_maker):
    await load_edition(session_maker, small_rows())
    places = await places_by_code(session_maker)
    async with session_maker() as session:
        post = Post(name="P", code="P1", place_id=places[LVIV_VILLAGE].id)
        session.add(post)
        await session.commit()
        post_id = post.id
    renamed = [replace(row, name="Renamed village") if row.code == LVIV_VILLAGE else row for row in small_rows()]
    await load_edition(session_maker, renamed, "renamed")
    async with session_maker() as session:
        row = (await session.exec(select(Post.place_id, Place.name).join(Place, col(Place.id) == col(Post.place_id))
                                  .where(col(Post.id) == post_id))).one()
        await session.commit()
    assert row == (places[LVIV_VILLAGE].id, "Renamed village")


async def test_a_post_keeps_its_place_when_the_edition_archives_it(session_maker):
    await load_edition(session_maker, small_rows())
    places = await places_by_code(session_maker)
    async with session_maker() as session:
        session.add(Post(name="P", code="P1", place_id=places[KAMIANKA_ASCII].id))
        await session.commit()
    await load_edition(session_maker, second_edition(small_rows()), "two")
    async with session_maker() as session:
        row = (await session.exec(select(Post.place_id, Place.is_deleted).join(Place, col(Place.id) == col(Post.place_id)))).one()
        await session.commit()
    assert row == (places[KAMIANKA_ASCII].id, True)


@pytest.mark.parametrize("size", [1, 3, 7])
async def test_the_batch_size_changes_nothing_but_the_number_of_transactions(session_maker, monkeypatch, size):
    monkeypatch.setattr(importer, "BATCH_SIZE", size)
    await load_edition(session_maker, small_rows())
    counts = await load_edition(session_maker, second_edition(small_rows()), "two")
    assert counts == EditionCounts(added=1, renamed=1, moved=1, recategorised=1, archived=1, unchanged=16)
    places = await places_by_code(session_maker)
    by_id = {place.id: place for place in places.values()}
    assert ancestor_codes(places[LVIV_DISTRICT], by_id)["settlement"] == LVIV_CITY
    assert ancestor_codes(places[VYNNYKY_VILLAGE], by_id)["hromada"] == LVIV_HROMADA
    assert ancestor_codes(places[KYIV_DISTRICT], by_id)["oblast"] == KYIV
    assert places[VINNYTSIA_CITY].parent_id == places[VINNYTSIA_HROMADA].id
    assert places[VYNNYKY_HROMADA].parent_id is not None


async def test_a_load_that_died_is_finished_by_running_the_same_file_again(session_maker):
    async with session_maker() as session:       # what a load leaves when it stops after its first transaction
        session.add(PlaceEdition(order_number="1321", edition_date=EDITION_DATE, file_name="one.csv",
                                 file_sha256=hashlib.sha256(b"one").hexdigest(), counts={"pending": True}))
        await session.commit()
    counts = await load_edition(session_maker, small_rows())
    assert counts.added == 20 and not counts.already_loaded
    assert await count(session_maker, PlaceEdition) == 1
    assert (await _editions(session_maker))[0].counts["added"] == 20
    assert (await load_edition(session_maker, small_rows())).already_loaded


async def test_rows_that_are_not_a_codifier_are_refused_before_anything_is_written(session_maker):
    rows = small_rows()
    orphan = CodifierRow(code="UA99000000000000001", category=PlaceCategory.VILLAGE, name="X", parent_code="UA00000000000000000")
    with pytest.raises(CodifierFormatError):
        await load_edition(session_maker, [*rows, orphan])
    assert await count(session_maker, Place) == 0 and await count(session_maker, PlaceEdition) == 0


@pytest.fixture
def cli_database(session_maker, monkeypatch):
    """The CLI reaches the database through app.backend.database: point it at the test engine"""
    from app.backend import database

    async def maker():
        return session_maker

    async def close():
        return None

    monkeypatch.setattr(database, "get_session_maker", maker)
    monkeypatch.setattr(database, "close_db", close)


async def test_the_import_command_loads_a_snapshot_and_reports(cli_database, session_maker, tmp_path, capsys):
    snapshot = tmp_path / "snapshot.csv.gz"
    write_codifier_csv(small_rows(), snapshot)
    assert await import_file(snapshot, "1321", EDITION_DATE, dry_run=True) == 0
    assert "dry run: nothing written" in capsys.readouterr().out and await count(session_maker, Place) == 0
    assert await import_file(snapshot, "1321", EDITION_DATE, dry_run=False) == 0
    assert "added: 20, renamed: 0" in capsys.readouterr().out and await count(session_maker, Place) == 20
    assert await import_file(snapshot, "1321", EDITION_DATE, dry_run=False) == 0
    assert "already loaded" in capsys.readouterr().out
    edition = (await _editions(session_maker))[0]
    assert edition.file_sha256 == file_sha256(snapshot) and edition.file_name == "snapshot.csv.gz"
    assert await status() == 0
    assert "edition 1: order 1321, date 2026-07-07" in capsys.readouterr().out


async def test_the_import_command_refuses_a_file_that_is_not_a_snapshot(cli_database, session_maker, tmp_path, capsys):
    wrong = tmp_path / "wrong.csv"
    wrong.write_text("code,name\nUA05000000000010236,X\n", encoding="utf-8")
    assert await import_file(wrong, "1", EDITION_DATE, dry_run=False) == 2
    assert "not a codifier snapshot" in capsys.readouterr().err and await count(session_maker, PlaceEdition) == 0
