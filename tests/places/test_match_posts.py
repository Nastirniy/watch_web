"""Task 9: the match-posts backfill (services/places/matcher.py, cli/places.py)"""
import csv

from sqlmodel import col, select

from app.backend.cli.places import match_lines, write_report
from app.backend.models.audit import AuditLog
from app.backend.models.post import Post
from app.backend.services.places.matcher import MatchStatus, match_posts
from tests.places.helpers import LVIV_CITY, VINNYTSIA_CITY, load_edition, places_by_code, small_rows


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
