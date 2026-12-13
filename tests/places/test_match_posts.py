"""Task 9: the match-posts backfill (services/places/matcher.py, cli/places.py)"""
import csv

from sqlmodel import col, select

from app.backend.cli.places import match_lines, write_report
from app.backend.models.audit import AuditLog
from app.backend.models.place import Place
from app.backend.models.post import Post
from app.backend.services.places.matcher import MatchStatus, match_posts
from tests.places.helpers import (
    IVANIVKA_HROMADA,
    LVIV_CITY,
    VINNYTSIA_CITY,
    VINNYTSIA_OBLAST,
    load_edition,
    places_by_code,
    small_rows,
)


async def _post(session_maker, code, region, city, place_id=None, is_deleted=False):
    async with session_maker() as session:
        post = Post(name=f"Post {code}", code=code, region=region, city=city, place_id=place_id, is_deleted=is_deleted)
        session.add(post)
        await session.commit()
        return post.id


async def _places_of(session_maker):
    async with session_maker() as session:
        return {code: place_id for code, place_id in (await session.exec(select(Post.code, Post.place_id))).all()}


async def _scene(session_maker):
    await load_edition(session_maker, small_rows())
    places = await places_by_code(session_maker)
    await _post(session_maker, "LVIV", "Львівська обл.", "Львів")
    await _post(session_maker, "VIN", "Вінницька", "  Вінниця ")
    await _post(session_maker, "KAM", "Вінницька", "Кам'янка")           # two settlements in the oblast
    await _post(session_maker, "RUD", "Вінницька", "Рудне")             # the only Rudne is in Lviv oblast
    await _post(session_maker, "TXT", None, "Львів")                    # no region: never guessed
    await _post(session_maker, "OLD", "Львівська", "Львів", place_id=places[LVIV_CITY].id)
    await _post(session_maker, "GONE", "Львівська", "Львів", is_deleted=True)
    return places


async def test_a_dry_run_reports_and_writes_nothing(session_maker):
    await _scene(session_maker)
    result = await match_posts(session_maker, apply=False)
    status = {m.post_code: m.status for m in result.plan}
    assert status == {"LVIV": MatchStatus.MATCHED, "VIN": MatchStatus.MATCHED, "KAM": MatchStatus.AMBIGUOUS,
                      "RUD": MatchStatus.UNKNOWN, "TXT": MatchStatus.NO_TEXT}
    assert (result.counts.matched, result.counts.bound) == (2, 0)
    assert (await _places_of(session_maker))["LVIV"] is None
    async with session_maker() as session:
        assert (await session.exec(select(AuditLog).where(col(AuditLog.event) == "post.update"))).all() == []
    assert match_lines(result.counts, apply=False)[0].startswith("dry run")


async def test_apply_binds_the_unique_matches_with_an_audit_row_and_a_second_run_is_a_no_op(session_maker, tmp_path):
    places = await _scene(session_maker)
    result = await match_posts(session_maker, apply=True)
    assert (result.counts.matched, result.counts.bound, result.counts.skipped) == (2, 2, 0)
    assert (result.counts.ambiguous, result.counts.unknown, result.counts.no_text) == (1, 1, 1)
    bound = await _places_of(session_maker)
    assert bound["LVIV"] == places[LVIV_CITY].id and bound["VIN"] == places[VINNYTSIA_CITY].id
    assert bound["KAM"] is None and bound["RUD"] is None and bound["TXT"] is None and bound["GONE"] is None
    assert bound["OLD"] == places[LVIV_CITY].id
    async with session_maker() as session:
        rows = (await session.exec(select(AuditLog).where(col(AuditLog.event) == "post.update"))).all()
    assert sorted(row.params["post_code"] for row in rows) == ["LVIV", "VIN"]
    assert all(row.params["via"] == "match_posts" and row.user_id is None for row in rows)
    again = await match_posts(session_maker, apply=True)
    assert (again.counts.matched, again.counts.bound) == (0, 0) and len(again.plan) == 3
    async with session_maker() as session:
        assert len((await session.exec(select(AuditLog).where(col(AuditLog.event) == "post.update"))).all()) == 2
    report = tmp_path / "out.csv"
    write_report(report, again.plan)
    lines = list(csv.DictReader(report.open(encoding="utf-8")))
    assert {line["post_code"]: line["status"] for line in lines} == {
        "KAM": "ambiguous", "RUD": "unknown", "TXT": "no_text"}
    assert next(line for line in lines if line["post_code"] == "KAM")["candidates"] == "2"


async def test_special_cities_prefixes_and_conservative_regions(session_maker):
    await load_edition(session_maker, small_rows())
    places = await places_by_code(session_maker)
    kyiv = places["UA80000000000093317"]
    async with session_maker() as session:
        sevastopol = Place(code="UA85000000000065278", level="oblast", category="K", name="Севастополь",
                           name_search="севастополь", source="codifier")
        session.add(sevastopol)
        await session.commit()
        await session.refresh(sevastopol)
    await _post(session_maker, "K1", None, "Київ")
    await _post(session_maker, "K2", "м. Київ", "місто Київ")
    await _post(session_maker, "K3", "Київська область", "Київ")
    await _post(session_maker, "K4", "Львівська", "Київ")              # an oblast that is not around Kyiv
    await _post(session_maker, "S1", "", "м.Севастополь")
    await _post(session_maker, "P1", "Львівська обл.", "м. Львів")
    await _post(session_maker, "P2", "Вінницька", "с. Кам'янка")       # still two Kamianka
    await _post(session_maker, "N1", "Львівська", None)
    plan = {m.post_code: m for m in (await match_posts(session_maker, apply=True)).plan}
    placed = await _places_of(session_maker)
    assert placed["K1"] == placed["K2"] == placed["K3"] == kyiv.id
    assert placed["S1"] == sevastopol.id and placed["P1"] == places[LVIV_CITY].id
    assert placed["K4"] is None and plan["K4"].status is MatchStatus.UNKNOWN
    assert plan["K1"].note == "special city" and plan["P1"].note == ""
    assert plan["P2"].status is MatchStatus.AMBIGUOUS and plan["N1"].status is MatchStatus.NO_TEXT


async def test_a_settlement_named_like_a_special_city_makes_it_ambiguous(session_maker):
    await load_edition(session_maker, small_rows())
    places = await places_by_code(session_maker)
    async with session_maker() as session:
        village = Place(code="UA05020020030099999", level="settlement", category="C", name="Київ", name_search="київ",
                        parent_id=places[IVANIVKA_HROMADA].id, oblast_id=places[VINNYTSIA_OBLAST].id,
                        source="codifier")
        session.add(village)
        await session.commit()
    await _post(session_maker, "AMB", "Вінницька", "Київ")
    await _post(session_maker, "OK", "Київська область", "Київ")      # only the special city accepts this region
    plan = {m.post_code: m for m in (await match_posts(session_maker, apply=False)).plan}
    assert plan["AMB"].status is MatchStatus.MATCHED and plan["AMB"].note == ""   # the village; Kyiv rejects "Вінницька"
    assert plan["OK"].status is MatchStatus.MATCHED and plan["OK"].note == "special city"
