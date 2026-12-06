"""The plural filters of the observation list and the search (user_ids, post_ids, signal_type_ids, corps_ids,
brigade_ids, statuses, disappeared_by_ids; the singles are not filters: an unknown parameter answers 422
extra_forbidden), and the updated_at / disappeared_at ranges."""
from datetime import datetime, timezone

import pytest

from app.backend.api.v1 import V1
from app.backend.enums.routes import ObservationRoutes, SearchRoutes
from app.backend.models.observation import Observation
from tests.helpers import (
    make_admin,
    make_dictionary,
    make_group,
    make_observation,
    make_post,
    make_user,
    observation_payload,
)


def _url(search: bool) -> str:
    return V1.path(SearchRoutes.OBSERVATIONS if search else ObservationRoutes.LIST_ALL)


def _ids(response, search: bool) -> set:
    assert response.status_code == 200, response.text
    items = response.json()["items"] if search else response.json()
    return {item["id"] for item in items}


async def _create(client, h, post_id, signal_type_id) -> int:
    response = await client.post(V1.path(ObservationRoutes.CREATE), json=observation_payload(post_id, signal_type_id),
                                 headers=h)
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_post_ids_lists_both_posts(client, db, headers, search):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    first, second, third = await make_post(db), await make_post(db), await make_post(db)
    made = [(await make_observation(db, admin, post, ids["signal_type_id"])).id for post in (first, second, third)]
    response = await client.get(_url(search), params={"post_ids": [first.id, second.id]}, headers=headers(admin))
    assert _ids(response, search) == set(made[:2])


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_post_ids_outside_scope_are_dropped(client, db, headers, search):
    """A post outside observation.view next to an own one is dropped; alone it answers 403 filter_outside_scope"""
    inside, outside = await make_post(db), await make_post(db)
    user = await make_user(db, perms=["observation.view"], post_id=inside.id)
    ids = await make_dictionary(db)
    admin = await make_admin(db)
    own = (await make_observation(db, admin, inside, ids["signal_type_id"])).id
    await make_observation(db, admin, outside, ids["signal_type_id"])
    response = await client.get(_url(search), params={"post_ids": [inside.id, outside.id]}, headers=headers(user))
    assert _ids(response, search) == {own}
    response = await client.get(_url(search), params={"post_ids": [outside.id]}, headers=headers(user))
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "filter_outside_scope" and "post_id" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_corps_ids_any_of(client, db, headers, search):
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    corps_a, corps_b, corps_c = [await make_group(db, kind="corps") for _ in range(3)]
    made = {}
    for corps in (corps_a, corps_b, corps_c):
        made[corps.id] = await _create(client, h, (await make_post(db, group_id=corps.id)).id, ids["signal_type_id"])
    response = await client.get(_url(search), params={"corps_ids": [corps_a.id, corps_b.id]}, headers=h)
    assert _ids(response, search) == {made[corps_a.id], made[corps_b.id]}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_brigade_ids_any_of(client, db, headers, search):
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    corps = await make_group(db, kind="corps")
    brigade_a, brigade_b, brigade_c = [await make_group(db, parent_id=corps.id, kind="brigade") for _ in range(3)]
    made = {}
    for brigade in (brigade_a, brigade_b, brigade_c):
        made[brigade.id] = await _create(client, h, (await make_post(db, group_id=brigade.id)).id, ids["signal_type_id"])
    response = await client.get(_url(search), params={"brigade_ids": [brigade_a.id, brigade_b.id]}, headers=h)
    assert _ids(response, search) == {made[brigade_a.id], made[brigade_b.id]}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_user_ids_and_signal_type_ids_any_of(client, db, headers, search):
    admin = await make_admin(db)
    post = await make_post(db)
    other = await make_user(db, perms=["observation.view"], post_id=post.id)
    first, second = await make_dictionary(db), await make_dictionary(db)
    mine = (await make_observation(db, admin, post, first["signal_type_id"])).id
    theirs = (await make_observation(db, other, post, second["signal_type_id"])).id
    h = headers(admin)
    by_user = await client.get(_url(search), params={"user_ids": [other.id]}, headers=h)
    assert _ids(by_user, search) == {theirs}
    both = await client.get(_url(search), params={"user_ids": [admin.id, other.id]}, headers=h)
    assert _ids(both, search) == {mine, theirs}
    by_type = await client.get(_url(search), params={"signal_type_ids": [first["signal_type_id"]]}, headers=h)
    assert _ids(by_type, search) == {mine}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_disappeared_by_ids_any_of(client, db, headers, search):
    """A column value like user_ids: only narrows, never 403 (a user the caller cannot view matches as well)"""
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    post, elsewhere = await make_post(db), await make_post(db)
    first, second, third = [await make_user(db, post_id=elsewhere.id) for _ in range(3)]
    made = {}
    for marker in (first, second, third):
        observation = await make_observation(db, admin, post, ids["signal_type_id"])
        await _set_times(db, observation.id, disappeared_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
                         disappeared_by=marker.id)
        made[marker.id] = observation.id
    await make_observation(db, admin, post, ids["signal_type_id"])   # never disappeared
    response = await client.get(_url(search), params={"disappeared_by_ids": [first.id, second.id]},
                                headers=headers(admin))
    assert _ids(response, search) == {made[first.id], made[second.id]}
    reader = await make_user(db, perms=["observation.view"], post_id=post.id)
    response = await client.get(_url(search), params={"disappeared_by_ids": [third.id, 10 ** 9]},
                                headers=headers(reader))
    assert _ids(response, search) == {made[third.id]}
    response = await client.get(_url(search), params={"disappeared_by_ids": [10 ** 9]}, headers=headers(reader))
    assert _ids(response, search) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_statuses_any_of(client, db, headers, search):
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    post = await make_post(db)
    active = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    disappeared = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    odd = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    for observation_id, status in ((disappeared, "disappeared"), (odd, "odd_stored")):
        row = await db.get(Observation, observation_id)
        row.status = status
        db.add(row)
    await db.commit()
    response = await client.get(_url(search), params={"statuses": ["disappeared"]}, headers=h)
    assert _ids(response, search) == {disappeared}
    response = await client.get(_url(search), params={"statuses": ["active", "disappeared"]}, headers=h)
    assert _ids(response, search) == {active, disappeared}, "a stored value outside the set matches no filter"


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name, value", [
    ("user_id", 1), ("post_id", 1), ("signal_type_id", 1), ("corps_id", 1), ("brigade_id", 1),
    ("status", "active"), ("status_in", "active"), ("disappeared_by", 1),
])
async def test_a_single_is_not_a_filter(client, db, headers, search, name, value):
    """The singles were removed for the plurals: like any parameter the list does not know, 422 extra_forbidden"""
    admin = await make_admin(db)
    response = await client.get(_url(search), params={name: value}, headers=headers(admin))
    assert response.status_code == 422, response.text
    items = response.json()["errors"]
    assert [(item["code"], item["parameter"]) for item in items] == [("extra_forbidden", name)]


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_comment_contains_follows_the_text_rule(client, db, headers, search):
    admin = await make_admin(db)
    response = await client.get(_url(search), params={"comment_contains": "abc"}, headers=headers(admin))
    assert response.status_code == 422, response.text
    first = response.json()["errors"][0]
    assert (first["code"], first["parameter"]) == ("text_control_character", "comment_contains")


async def _set_times(db, observation_id, **values):
    row = await db.get(Observation, observation_id)
    for name, value in values.items():
        setattr(row, name, value)
    db.add(row)
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_updated_at_range(client, db, headers, search):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    post = await make_post(db)
    early = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    late = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    await _set_times(db, early, updated_at=datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc))
    await _set_times(db, late, updated_at=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc))
    h = headers(admin)
    after = await client.get(_url(search), params={"updated_at_from": "2026-11-10T00:00:00Z"}, headers=h)
    assert _ids(after, search) == {late}
    before = await client.get(_url(search), params={"updated_at_to": "2026-11-10T00:00:00Z"}, headers=h)
    assert _ids(before, search) == {early}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_disappeared_at_range(client, db, headers, search):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    post = await make_post(db)
    early = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    late = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    await make_observation(db, admin, post, ids["signal_type_id"])   # never disappeared: outside any range
    await _set_times(db, early, disappeared_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc))
    await _set_times(db, late, disappeared_at=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc))
    h = headers(admin)
    after = await client.get(_url(search), params={"disappeared_at_from": "2026-11-15T00:00:00Z"}, headers=h)
    assert _ids(after, search) == {late}
    before = await client.get(_url(search), params={"disappeared_at_to": "2026-11-15T00:00:00Z"}, headers=h)
    assert _ids(before, search) == {early}
