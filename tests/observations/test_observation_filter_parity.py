"""The observation list, search, count and the report select the same observations: one condition builder."""
import dataclasses
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlmodel import select

from app.backend.enums.general import BandRows, FrequencyKind, ObservationReportType, ObservationStatus, TagMatch
from app.backend.filters.observation_filter import (
    ObservationCriteria, ObservationFilterService, ObservationMatch,
)
from app.backend.filters.observation_frequency_filter import ObservationFrequencyFilter
from app.backend.filters.observation_report_filter import ObservationReportCriteria, ObservationReportFilter
from app.backend.models.observation import Observation
from tests.helpers import make_dictionary, make_observation, make_post, make_user
from tests.observations.test_tags_on_observations import attach_tag

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


async def scene(db):
    """Four observations that differ in status, duration, creation time, user, signal type, tags and bands"""
    post = await make_post(db)
    first, second = await make_dictionary(db), await make_dictionary(db)
    alice = await make_user(db, perms=["observation.view"], post_id=post.id)
    bob = await make_user(db, perms=["observation.view"], post_id=post.id)
    rows = [
        (alice, first, ObservationStatus.ACTIVE, 60, 1, [("rc", "100", "200")]),
        (alice, second, ObservationStatus.DISAPPEARED, 300, 5, [("video", "5700", "5800")]),
        (bob, first, ObservationStatus.DISAPPEARED, 900, 9, [("rc", "400", "500"), ("video", "900", "1000")]),
        (bob, second, ObservationStatus.ACTIVE, None, 12, [("rc", "100", "200")]),
    ]
    made = []
    for user, ids, status, duration, day, bands in rows:
        observation = await make_observation(db, user, post, ids["signal_type_id"], bands=bands)
        row = (await db.exec(select(Observation).where(Observation.id == observation.id))).one()
        row.status = status.value
        row.duration_seconds = duration
        row.created_at = NOW.replace(day=day)
        row.observed_at = NOW.replace(day=day)
        db.add(row)
        await db.commit()
        made.append(observation.id)
    tags = [first["tag_id"], second["tag_id"]]
    for index, tag in ((0, tags[0]), (0, tags[1]), (1, tags[0]), (2, tags[1])):
        await attach_tag(db, await db.get(Observation, made[index]), tag)
    return {"post": post, "alice": alice, "bob": bob, "ids": made, "signal": [first["signal_type_id"], second["signal_type_id"]],
            "tags": tags}


def combos(s):
    def day(n):
        return NOW.replace(day=n)

    return {
        "status_and_all_tags": dict(statuses=[ObservationStatus.ACTIVE], tag_ids=s["tags"], tag_match=TagMatch.ALL),
        "status_and_any_tags": dict(statuses=[ObservationStatus.DISAPPEARED], tag_ids=s["tags"]),
        "duration_and_created": dict(duration_from=100, duration_to=1000, created_at_from=day(4), created_at_to=day(10)),
        "user_and_signal_type": dict(user_ids=[s["bob"].id], signal_type_ids=[s["signal"][1]]),
        "center_range_without_kind": dict(frequency_center_from=Decimal("100"), frequency_center_to=Decimal("200")),
        "center_range_and_kind": dict(frequency_center_from=Decimal("100"), frequency_center_to=Decimal("1000"),
                                      frequency_kind=FrequencyKind.VIDEO),
        "observed_range": dict(observed_at_from=day(5), observed_at_to=day(9)),
        "post": dict(post_ids=[s["post"].id]),
    }


COMBO_NAMES = ["status_and_all_tags", "status_and_any_tags", "duration_and_created", "user_and_signal_type",
               "center_range_without_kind", "center_range_and_kind", "observed_range", "post"]


@pytest.mark.asyncio
@pytest.mark.parametrize("band_rows", list(BandRows))
@pytest.mark.parametrize("name", COMBO_NAMES)
async def test_list_and_report_select_the_same_observations(db, name, band_rows):
    """band_rows changes the rows of an observation, never which observations the report selects"""
    s = await scene(db)
    fields = combos(s)[name]
    listed_query = ObservationFilterService.apply_filters_for_count(
        select(Observation.id), ObservationCriteria(**fields), unit_condition=None)
    listed = {row for row in (await db.exec(listed_query)).all()}
    report_query = ObservationReportFilter.build_query(
        ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS, band_rows=band_rows, **fields),
        unit_condition=None)
    reported = {band.observation_id for band in (await db.exec(report_query)).all()}
    assert listed == reported
    assert listed, "the combination selects something, so the comparison means something"
    assert listed != set(s["ids"]) or name == "post", "and not everything"


def test_criteria_has_no_singles():
    """The list filters by the plurals only, the names of the report body; id stays (list and search only)"""
    names = {field.name for field in dataclasses.fields(ObservationCriteria)}
    assert not names & {"user_id", "post_id", "signal_type_id", "corps_id", "brigade_id", "status", "status_in"}
    assert issubclass(ObservationCriteria, ObservationMatch) and "id" in names


@pytest.mark.asyncio
async def test_empty_statuses_matches_nothing(db):
    s = await scene(db)

    async def ids(**fields):
        query = ObservationFilterService.apply_filters_for_count(
            select(Observation.id), ObservationCriteria(**fields), unit_condition=None)
        return set((await db.exec(query)).all())

    assert await ids(statuses=[]) == set(), "an empty list matches nothing"
    assert await ids(statuses=None) == set(s["ids"]), "None is no filter"
    assert await ids(statuses=[ObservationStatus.DISAPPEARED]) == {s["ids"][1], s["ids"][2]}
    assert await ids(statuses=[ObservationStatus.ACTIVE, ObservationStatus.DISAPPEARED]) == set(s["ids"])


def test_shown_band_subquery_without_include_deleted_has_only_the_band_rule():
    """rows_query already requires a live observation: without include_deleted the band subquery of band_rows all
    carries only the band's own archive flag; with include_deleted the full rule (the archived posts included)"""
    plain = str(ObservationFrequencyFilter.observation_has_shown_band([]))
    assert "band.is_deleted" in plain and "observations.is_deleted" not in plain, plain
    archived = str(ObservationFrequencyFilter.observation_has_shown_band([], include_deleted=True,
                                                                         archived_post_ids=[1]))
    assert "observations.is_deleted" in archived and "observations.post_id" in archived, archived
