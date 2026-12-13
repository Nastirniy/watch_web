"""The importer under concurrency, truncation and failure: the lease, the refusals, the resume (importer.py)"""
import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, update
from sqlmodel import col, select

from app.backend.models.audit import AuditLog
from app.backend.models.place import Place, PlaceEdition
from app.backend.services.places import importer
from app.backend.services.places.importer import (
    EditionBusyError,
    EditionCounts,
    ImportRefusedError,
    abandon_edition,
)
from tests.places.helpers import (
    EDITION_DATE,
    IVANIVKA_HROMADA,
    KAMIANKA_ASCII,
    KYIV,
    KYIV_DISTRICT,
    LVIV_OBLAST,
    LVIV_VILLAGE,
    VINNYTSIA_CITY,
    ancestor_codes,
    load_edition,
    name_hash,
    places_by_code,
    second_edition,
    small_rows,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def editions(session_maker) -> list:
    async with session_maker() as session:
        rows = (await session.exec(select(PlaceEdition).order_by(col(PlaceEdition.id)))).all()
        await session.commit()
    return list(rows)


async def place_count(session_maker) -> int:
    async with session_maker() as session:
        total = (await session.exec(select(func.count()).select_from(Place))).one()
        await session.commit()
    return total


async def audits(session_maker) -> list:
    async with session_maker() as session:
        rows = (await session.exec(select(AuditLog).where(col(AuditLog.event) == "place.import"))).all()
        await session.commit()
    return list(rows)


async def pending_edition(session_maker, name: str, *, lease: timedelta | None, order_number: str = "1321") -> int:
    """A load that started (and maybe died): its row, with a lease that ends `lease` from now (None: released)"""
    async with session_maker() as session:
        row = PlaceEdition(order_number=order_number, edition_date=EDITION_DATE, file_name=f"{name}.csv",
                           file_sha256=name_hash(name), claim_token="someoneelse",
                           claimed_until=utc_now() + lease if lease is not None else None,
                           counts={"added": 0, "renamed": 0, "moved": 0, "recategorised": 0, "archived": 0,
                                   "restored": 0})
        session.add(row)
        await session.commit()
        return row.id


# ---- I1: the lease

async def test_a_run_is_refused_while_another_holds_the_edition(session_maker):
    await pending_edition(session_maker, "one", lease=timedelta(minutes=2))
    with pytest.raises(EditionBusyError):
        await load_edition(session_maker, small_rows())
    assert await place_count(session_maker) == 0 and await audits(session_maker) == []


async def test_another_file_is_refused_while_an_edition_runs_or_is_left_half_done(session_maker):
    edition_id = await pending_edition(session_maker, "one", lease=timedelta(minutes=2))
    with pytest.raises(EditionBusyError):
        await load_edition(session_maker, small_rows(), "two")
    async with session_maker() as session:       # the lease ends: the edition is half done, not running
        await session.exec(update(PlaceEdition).values(claimed_until=utc_now() - timedelta(seconds=1)))
        await session.commit()
    with pytest.raises(ImportRefusedError, match=f"--abandon {edition_id}"):
        await load_edition(session_maker, small_rows(), "two")
    assert await place_count(session_maker) == 0


async def test_a_stale_lease_is_taken_over_and_the_edition_finished(session_maker):
    await pending_edition(session_maker, "one", lease=timedelta(seconds=-5))
    counts = await load_edition(session_maker, small_rows())
    assert counts == EditionCounts(added=20)
    (edition,) = await editions(session_maker)
    assert edition.loaded_at is not None and edition.claim_token is None and edition.claimed_until is None
    assert len(await audits(session_maker)) == 1


async def test_abandoning_an_edition_frees_the_way_and_the_file(session_maker):
    edition_id = await pending_edition(session_maker, "one", lease=timedelta(minutes=2))
    assert await abandon_edition(session_maker, edition_id) is False, "a run holds it"
    async with session_maker() as session:
        await session.exec(update(PlaceEdition).values(claimed_until=None))
        await session.commit()
    assert await abandon_edition(session_maker, edition_id) is True
    assert await abandon_edition(session_maker, edition_id) is False, "no longer pending"
    assert (await load_edition(session_maker, small_rows(), "two")).added == 20
    # the file of the abandoned edition can be loaded again (here as a different edition, nothing is archived)
    again = await load_edition(session_maker, small_rows(), "one")
    assert again.already_loaded is False and again.added == 0 and again.unchanged == 20


@pytest.mark.separate_connections
async def test_two_runs_at_once_load_one_edition(session_maker):
    results = await asyncio.gather(load_edition(session_maker, small_rows()), load_edition(session_maker, small_rows()),
                                   return_exceptions=True)
    done = [r for r in results if isinstance(r, EditionCounts) and not r.already_loaded]
    refused = [r for r in results if isinstance(r, EditionBusyError) or
               (isinstance(r, EditionCounts) and r.already_loaded)]
    assert len(done) == 1 and len(refused) == 1, results
    assert done[0].added == 20
    assert len(await editions(session_maker)) == 1 and len(await audits(session_maker)) == 1
    assert await place_count(session_maker) == 20


async def test_a_run_that_lost_its_lease_rolls_its_batch_back(session_maker, monkeypatch):
    monkeypatch.setattr(importer, "BATCH_SIZE", 3)
    original = importer._record_progress
    calls = []

    async def another_run_holds_the_edition_from_the_second_batch(session, claim, tally):
        calls.append(1)
        await original(session, replace(claim, token="stolen") if len(calls) >= 2 else claim, tally)

    monkeypatch.setattr(importer, "_record_progress", another_run_holds_the_edition_from_the_second_batch)
    with pytest.raises(EditionBusyError):
        await load_edition(session_maker, small_rows())
    assert await place_count(session_maker) == 3, "the second batch was rolled back with its counts"
    assert await audits(session_maker) == []


# ---- I2: a truncated edition

async def test_an_edition_that_archives_too_much_is_refused_and_nothing_is_written(session_maker, monkeypatch):
    monkeypatch.setattr(importer, "MIN_ARCHIVE_LIMIT", 3)
    await load_edition(session_maker, small_rows())
    before = {code: place.updated_at for code, place in (await places_by_code(session_maker)).items()}
    truncated = small_rows()[:10]                       # 10 places vanish
    dry = await load_edition(session_maker, truncated, "cut", dry_run=True)
    assert dry.archived == 10 and dry.refusal is not None and "--allow-archive 10" in dry.refusal
    for allowed in (None, 9):
        with pytest.raises(ImportRefusedError, match="--allow-archive 10"):
            await load_edition(session_maker, truncated, "cut", allow_archive=allowed)
    assert len(await editions(session_maker)) == 1, "the refusal opened no edition"
    assert before == {code: place.updated_at for code, place in (await places_by_code(session_maker)).items()}
    assert (await load_edition(session_maker, truncated, "cut", allow_archive=10)).archived == 10


async def test_an_oblast_level_place_never_vanishes_without_the_explicit_number(session_maker):
    await load_edition(session_maker, small_rows())
    without_kyiv = [row for row in small_rows() if row.code not in (KYIV, KYIV_DISTRICT, "UA80000000000127863")]
    with pytest.raises(ImportRefusedError, match="oblast-level"):
        await load_edition(session_maker, without_kyiv, "cut")        # 3 places, well inside the limit
    assert (await load_edition(session_maker, without_kyiv, "cut", allow_archive=3)).archived == 3


async def test_an_edition_older_than_the_latest_is_refused_unless_allowed(session_maker):
    await load_edition(session_maker, small_rows())
    older = date(2026, 1, 1)
    with pytest.raises(ImportRefusedError, match="--allow-older"):
        await load_edition(session_maker, second_edition(small_rows()), "two", edition_date=older)
    assert (await load_edition(session_maker, second_edition(small_rows()), "two", edition_date=older,
                               allow_older=True)).added == 1


async def test_a_too_long_order_number_is_refused(session_maker):
    with pytest.raises(ImportRefusedError):
        await load_edition(session_maker, small_rows(), order_number="9" * 33)


# ---- I4: a resumed load

async def test_a_load_that_dies_after_some_batches_resumes_with_the_counts_of_one_run(session_maker, monkeypatch):
    await load_edition(session_maker, small_rows())
    expected = await _single_run_counts(session_maker, second_edition(small_rows()))
    monkeypatch.setattr(importer, "BATCH_SIZE", 3)
    original = importer._record_progress
    calls = []

    async def die_in_the_fourth_batch(session, claim, tally):
        calls.append(1)
        if len(calls) == 4:
            raise RuntimeError("the process died")
        await original(session, claim, tally)

    monkeypatch.setattr(importer, "_record_progress", die_in_the_fourth_batch)
    with pytest.raises(RuntimeError):
        await load_edition(session_maker, second_edition(small_rows()), "two")
    partial = (await editions(session_maker))[1]
    assert partial.loaded_at is None and partial.claimed_until is None, "a failure gives the lease back"
    assert 0 < sum(partial.counts.values()) < sum(expected.stored().values()), partial.counts
    assert len(await audits(session_maker)) == 1

    monkeypatch.setattr(importer, "_record_progress", original)
    with pytest.raises(ImportRefusedError, match="same --order and --date"):
        await load_edition(session_maker, second_edition(small_rows()), "two", order_number="999")
    resumed = await load_edition(session_maker, second_edition(small_rows()), "two")
    assert resumed.stored() == expected.stored()
    finished = (await editions(session_maker))[1]
    assert finished.counts == expected.stored() and finished.loaded_at is not None
    rows = await audits(session_maker)
    assert len(rows) == 2 and rows[1].params["order_number"] == "1321"
    assert {key: rows[1].params[key] for key in expected.stored()} == expected.stored()


async def _single_run_counts(session_maker, rows) -> EditionCounts:
    return await load_edition(session_maker, rows, "reference", dry_run=True)


# ---- M4: the places no edition row feeds follow their stored parent

async def test_an_archived_place_follows_the_unit_it_stays_under(session_maker):
    rows = small_rows()
    await load_edition(session_maker, rows)
    subtree = {IVANIVKA_HROMADA, KAMIANKA_ASCII, "UA05020020020055555"}
    moved = [row for row in rows if row.code not in subtree]
    moved += [replace(row, parent_code="UA46060000000042606") if row.code == IVANIVKA_HROMADA else row
              for row in rows if row.code in subtree and row.code != KAMIANKA_ASCII]     # Kamianka vanishes
    counts = await load_edition(session_maker, moved, "moved")
    assert counts.archived == 1 and counts.moved == 1
    places = await places_by_code(session_maker)
    by_id = {place.id: place for place in places.values()}
    assert places[KAMIANKA_ASCII].is_deleted
    assert ancestor_codes(places[KAMIANKA_ASCII], by_id)["oblast"] == LVIV_OBLAST


async def test_every_place_of_a_second_edition_names_it_as_its_edition(session_maker):
    await load_edition(session_maker, small_rows())
    await load_edition(session_maker, second_edition(small_rows()), "two")
    first, second = await editions(session_maker)
    places = await places_by_code(session_maker)
    assert places[VINNYTSIA_CITY].edition_id == second.id, "an unchanged place is refreshed"
    assert places[LVIV_VILLAGE].edition_id == second.id
    assert places[KAMIANKA_ASCII].edition_id == first.id, "an archived place keeps the edition it last came from"


async def test_a_city_directly_under_an_oblast_has_empty_middle_levels(session_maker):
    from app.backend.enums.general import PlaceCategory
    from app.backend.services.places.codifier import CodifierRow
    oblast, city = "UA32000000000030001", "UA32000000000090002"
    rows = [CodifierRow(code=oblast, category=PlaceCategory.OBLAST, name="Test oblast", parent_code=None),
            CodifierRow(code=city, category=PlaceCategory.CITY, name="Test city", parent_code=oblast)]
    await load_edition(session_maker, rows, "gap")
    places = await places_by_code(session_maker)
    assert (places[city].oblast_id, places[city].raion_id, places[city].hromada_id, places[city].settlement_id) == \
        (places[oblast].id, None, None, None)
