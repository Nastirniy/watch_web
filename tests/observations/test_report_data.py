"""The data of a report read directly: the row limit, an empty scope, the coverage line, the unit labels and places"""
import pytest

from app.backend.auth.context import load_scope_tree
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import ObservationReportType, ScopeGroupKind, UnitPlacement
from app.backend.errors.coded import CodedError
from app.backend.filters.observation_report_filter import ObservationReportCriteria
from app.backend.services.observation_report_data import load_report_data, load_report_places
from app.backend.services.units import asked_unit_ids
from tests.helpers import make_dictionary, make_group, make_observation, make_place, make_post, make_user


def _criteria(report_type=ObservationReportType.ALL_FIELDS, **filters):
    return ObservationReportCriteria(report_type=report_type, **filters)


async def _data(db, criteria, scope=None, max_rows=100):
    tree = await load_scope_tree(db)
    return await load_report_data(db, tree, criteria, scope, None, asked_unit_ids(criteria), max_rows)


async def test_load_report_data_raises_over_the_row_limit(db):
    ids = await make_dictionary(db)
    post = await make_post(db)
    user = await make_user(db, post_id=post.id)
    for _ in range(3):
        await make_observation(db, user, post, ids["signal_type_id"])
    assert len((await _data(db, _criteria(), max_rows=3)).frequencies) == 3
    with pytest.raises(CodedError) as caught:
        await _data(db, _criteria(), max_rows=2)
    assert caught.value.code == ErrorCode.REPORT_TOO_LARGE and caught.value.params == {"max_rows": 2}


async def test_load_report_data_empty_scope_gives_no_rows(db):
    ids = await make_dictionary(db)
    post = await make_post(db)
    user = await make_user(db, post_id=post.id)
    await make_observation(db, user, post, ids["signal_type_id"])
    data = await _data(db, _criteria(), scope=frozenset())
    assert data.frequencies == []
    assert data.coverage.all_posts is False and data.coverage.post_count == 0
    everything = await _data(db, _criteria(), scope=None)
    assert len(everything.frequencies) == 1 and everything.coverage.all_posts is True


async def test_load_report_data_coverage_counts_live_posts_and_names_units(db):
    corps = await make_group(db, name="Corps C", kind="corps")
    live = await make_post(db, group_id=corps.id)
    gone = await make_post(db, group_id=corps.id)
    gone.is_deleted = True
    db.add(gone)
    await db.commit()
    data = await _data(db, _criteria(), scope=frozenset({live.id, gone.id}))
    assert data.coverage.all_posts is False and data.coverage.post_count == 1
    assert [(unit.id, unit.name) for unit in data.coverage.units] == [(corps.id, "Corps C")]


async def test_load_report_data_unit_labels_follow_the_report_type(db):
    ids = await make_dictionary(db)
    corps = await make_group(db, name="Corps U", kind="corps")
    post = await make_post(db, group_id=corps.id)
    user = await make_user(db, post_id=post.id)
    observation = await make_observation(db, user, post, ids["signal_type_id"])
    full = await _data(db, _criteria(corps_ids=[corps.id], placement=UnitPlacement.CURRENT))
    assert full.units[observation.id][ScopeGroupKind.CORPS.value].name == "Corps U"
    assert [(label.id, label.name) for label in full.unit_filters.values()] == [(corps.id, "Corps U")]
    preset = await _data(db, _criteria(ObservationReportType.RC_FREQ_PART, corps_ids=[corps.id], placement=UnitPlacement.CURRENT))
    assert preset.units == {} and list(preset.unit_filters) == [corps.id]


async def test_load_report_places_only_for_all_fields(db):
    ids = await make_dictionary(db)
    place = await make_place(db, name="Report place")
    post = await make_post(db)
    post.place_id = place.id
    db.add(post)
    await db.commit()
    user = await make_user(db, post_id=post.id)
    await make_observation(db, user, post, ids["signal_type_id"])
    bands = (await _data(db, _criteria())).frequencies
    assert list(await load_report_places(db, bands, ObservationReportType.ALL_FIELDS)) == [place.id]
    assert await load_report_places(db, bands, ObservationReportType.RC_FREQ_PART) == {}
