"""The plural filters of the observation list and the search (user_ids, post_ids, signal_type_ids, corps_ids,
brigade_ids, statuses), the singles that stay as deprecated spellings, the refusal of both spellings together, and
the updated_at / disappeared_at ranges."""
from datetime import datetime, timezone

import pytest

from app.backend.api.v1 import V1
from app.backend.enums.routes import ObservationRoutes, SearchRoutes
from app.backend.models.observation import Observation
from tests.helpers import make_admin, make_dictionary, make_group, make_observation, make_post, make_user, observation_payload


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
async def test_post_ids_outside_scope_is_403(client, db, headers, search):
    inside, outside = await make_post(db), await make_post(db)
    user = await make_user(db, perms=["observation.view"], post_id=inside.id)
    response = await client.get(_url(search), params={"post_ids": [inside.id, outside.id]}, headers=headers(user))
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "post_access_denied"
    assert response.json()["post_id"] == outside.id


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
async def test_statuses_any_of(client, db, headers, search):
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    post = await make_post(db)
    active = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    confirmed = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    review = (await make_observation(db, admin, post, ids["signal_type_id"])).id
    for observation_id, status in ((confirmed, "confirmed"), (review, "under_review")):
        row = await db.get(Observation, observation_id)
        row.status = status
        db.add(row)
    await db.commit()
    response = await client.get(_url(search), params={"statuses": ["active", "confirmed"]}, headers=h)
    assert _ids(response, search) == {active, confirmed}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_single_still_works(client, db, headers, search):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    first, second = await make_post(db), await make_post(db)
    wanted = (await make_observation(db, admin, first, ids["signal_type_id"])).id
    await make_observation(db, admin, second, ids["signal_type_id"])
    response = await client.get(_url(search), params={"post_id": first.id}, headers=headers(admin))
    assert _ids(response, search) == {wanted}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_single_and_plural_given_twice(client, db, headers, search):
    admin = await make_admin(db)
    post = await make_post(db)
    response = await client.get(_url(search), params={"post_id": post.id, "post_ids": [post.id]}, headers=headers(admin))
    assert response.status_code == 422, response.text
    first = response.json()["errors"][0]
    assert first["code"] == "filter_given_twice" and first["parameter"] == "post_ids"


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_status_and_status_in_given_twice(client, db, headers, search):
    admin = await make_admin(db)
    response = await client.get(_url(search), params={"status": "active", "status_in": ["confirmed"]},
                                headers=headers(admin))
    assert response.status_code == 422, response.text
    first = response.json()["errors"][0]
    assert first["code"] == "filter_given_twice" and first["parameter"] == "status_in"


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
