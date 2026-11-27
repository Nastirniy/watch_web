"""The observation list, search, count and the report select the same observations: one condition builder."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlmodel import select

from app.backend.enums.general import ObservationReportType, ObservationStatus, TagMatch
from app.backend.api.v1 import V1
from app.backend.enums.routes import ObservationRoutes
from app.backend.filters.observation_filter import (
    ObservationCriteria, ObservationFilterService, ObservationMatch, fold_singles,
)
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
        (alice, second, ObservationStatus.CONFIRMED, 300, 5, [("video", "5700", "5800")]),
        (bob, first, ObservationStatus.CONFIRMED, 900, 9, [("rc", "400", "500"), ("video", "900", "1000")]),
        (bob, second, ObservationStatus.UNDER_REVIEW, None, 12, [("rc", "100", "200")]),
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
    day = lambda n: NOW.replace(day=n)
    return {
        "status_and_all_tags": dict(statuses=[ObservationStatus.ACTIVE, ObservationStatus.CONFIRMED],
                                    tag_ids=s["tags"], tag_match=TagMatch.ALL),
        "status_and_any_tags": dict(statuses=[ObservationStatus.CONFIRMED], tag_ids=s["tags"]),
        "duration_and_created": dict(duration_from=100, duration_to=1000, created_at_from=day(4), created_at_to=day(10)),
        "user_and_signal_type": dict(user_ids=[s["bob"].id], signal_type_ids=[s["signal"][1]]),
        "center_range_without_kind": dict(frequency_center_from=Decimal("100"), frequency_center_to=Decimal("200")),
        "observed_range": dict(observed_at_from=day(5), observed_at_to=day(9)),
        "post": dict(post_ids=[s["post"].id]),
    }


COMBO_NAMES = ["status_and_all_tags", "status_and_any_tags", "duration_and_created", "user_and_signal_type",
               "center_range_without_kind", "observed_range", "post"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", COMBO_NAMES)
async def test_list_and_report_select_the_same_observations(db, name):
    s = await scene(db)
    fields = combos(s)[name]
    listed_query = ObservationFilterService.apply_filters_for_count(
        select(Observation.id), ObservationCriteria(**fields), unit_condition=None)
    listed = {row for row in (await db.exec(listed_query)).all()}
    report_query = ObservationReportFilter.build_query(
        ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS, **fields), unit_condition=None)
    reported = {band.observation_id for band in (await db.exec(report_query)).all()}
    assert listed == reported
    assert listed, "the combination selects something, so the comparison means something"
    assert listed != set(s["ids"]) or name == "post", "and not everything"


def test_fold_singles_turns_singles_into_one_element_lists():
    folded = fold_singles(ObservationCriteria(
        user_id=1, post_id=2, signal_type_id=3, corps_id=4, brigade_id=5, status=ObservationStatus.ACTIVE, page=3))
    assert (folded.user_ids, folded.post_ids, folded.signal_type_ids) == ([1], [2], [3])
    assert (folded.corps_ids, folded.brigade_ids, folded.statuses) == ([4], [5], [ObservationStatus.ACTIVE])
    assert (folded.user_id, folded.post_id, folded.signal_type_id, folded.corps_id, folded.brigade_id,
            folded.status, folded.status_in) == (None,) * 7
    assert folded.page == 3

    in_list = fold_singles(ObservationCriteria(status_in=[ObservationStatus.ACTIVE, ObservationStatus.CONFIRMED]))
    assert in_list.statuses == [ObservationStatus.ACTIVE, ObservationStatus.CONFIRMED] and in_list.status_in is None

    plural = fold_singles(ObservationCriteria(user_ids=[7, 8]))
    assert plural.user_ids == [7, 8]
    assert isinstance(plural, ObservationCriteria) and isinstance(plural, ObservationMatch)


def test_fold_singles_status_with_status_in():
    disjoint = fold_singles(ObservationCriteria(status=ObservationStatus.ACTIVE, status_in=[ObservationStatus.CONFIRMED]))
    assert disjoint.statuses == [] and disjoint.status is None and disjoint.status_in is None
    overlap = fold_singles(ObservationCriteria(
        status=ObservationStatus.ACTIVE, status_in=[ObservationStatus.ACTIVE, ObservationStatus.CONFIRMED]))
    assert overlap.statuses == [ObservationStatus.ACTIVE]
    empty_in = fold_singles(ObservationCriteria(status=ObservationStatus.ACTIVE, status_in=[]))
    assert empty_in.statuses == [ObservationStatus.ACTIVE], "status_in=[] never filtered, status does"
    assert fold_singles(ObservationCriteria(status_in=[])).statuses is None, "status_in=[] alone is no filter"


@pytest.mark.asyncio
async def test_list_endpoint_status_with_disjoint_status_in_matches_nothing(client, db, headers):
    s = await scene(db)
    url = V1.path(ObservationRoutes.LIST_ALL)
    both = await client.get(url, params={"status": "active", "status_in": ["confirmed"]}, headers=headers(s["alice"]))
    assert both.status_code == 200 and both.json() == []
    only = await client.get(url, params={"status": "confirmed"}, headers=headers(s["alice"]))
    assert {o["id"] for o in only.json()} == {s["ids"][1], s["ids"][2]}


@pytest.mark.asyncio
async def test_status_with_disjoint_status_in_matches_nothing(db):
    s = await scene(db)

    async def ids(**fields):
        query = ObservationFilterService.apply_filters_for_count(
            select(Observation.id), ObservationCriteria(**fields), unit_condition=None)
        return set((await db.exec(query)).all())

    confirmed = {s["ids"][1], s["ids"][2]}
    assert await ids(status=ObservationStatus.ACTIVE, status_in=[ObservationStatus.CONFIRMED]) == set()
    assert await ids(status=ObservationStatus.CONFIRMED, status_in=[]) == confirmed
    assert await ids(status_in=[]) == set(s["ids"])
    assert await ids(status=ObservationStatus.CONFIRMED, status_in=[ObservationStatus.CONFIRMED]) == confirmed
