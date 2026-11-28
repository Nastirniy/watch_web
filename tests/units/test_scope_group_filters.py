"""Filters of the scope group list (GET /scope-groups): parent_ids (direct children of any of the groups; the single
parent_id is not a filter: 422 extra_forbidden), description_contains (the free-text rule, at most 100 characters),
created_at_from / created_at_to (inclusive)."""
from datetime import datetime

import pytest

from app.backend.api.v1 import V1
from app.backend.enums.routes import ScopeGroupRoutes
from tests.helpers import make_admin, make_group

ROOT = V1.path(ScopeGroupRoutes.ROOT)


def _ids(response) -> set:
    assert response.status_code == 200, response.text
    return {group["id"] for group in response.json()}


async def test_parent_ids_any_of(client, db, headers):
    h = headers(await make_admin(db))
    east, west, south = await make_group(db, "East"), await make_group(db, "West"), await make_group(db, "South")
    kharkiv = await make_group(db, "Kharkiv", parent_id=east.id)
    lviv = await make_group(db, "Lviv", parent_id=west.id)
    deep = await make_group(db, "Deep", parent_id=kharkiv.id)
    await make_group(db, "Odesa", parent_id=south.id)
    assert _ids(await client.get(ROOT, params={"parent_ids": [east.id, west.id]}, headers=h)) == {kharkiv.id, lviv.id}
    assert _ids(await client.get(ROOT, params={"parent_ids": [kharkiv.id]}, headers=h)) == {deep.id}
    assert _ids(await client.get(ROOT, params={"parent_ids": [987654]}, headers=h)) == set()


async def test_a_single_parent_is_not_a_filter(client, db, headers):
    h = headers(await make_admin(db))
    east = await make_group(db, "East")
    response = await client.get(ROOT, params={"parent_id": east.id}, headers=h)
    assert response.status_code == 422, response.text
    assert [(item["code"], item["parameter"]) for item in response.json()["errors"]] == [("extra_forbidden", "parent_id")]


async def test_description_contains(client, db, headers):
    h = headers(await make_admin(db))
    north = await make_group(db, "North")
    north.description = "Border sector, 50% coverage"
    other = await make_group(db, "Other")
    other.description = "Rear"
    db.add_all([north, other])
    await db.commit()
    assert _ids(await client.get(ROOT, params={"description_contains": "BORDER"}, headers=h)) == {north.id}
    assert _ids(await client.get(ROOT, params={"description_contains": "50%"}, headers=h)) == {north.id}
    assert _ids(await client.get(ROOT, params={"description_contains": "0%c"}, headers=h)) == set()


@pytest.mark.parametrize("value, code", [("x" * 101, "string_too_long"), ("a\u0007b", "text_control_character"),
                                         ("<script>alert(1)</script>", "text_script_pattern")])
async def test_description_contains_follows_the_free_text_rule(client, db, headers, value, code):
    h = headers(await make_admin(db))
    response = await client.get(ROOT, params={"description_contains": value}, headers=h)
    assert response.status_code == 422, response.text
    assert [item["code"] for item in response.json()["errors"]] == [code]


async def test_created_at_bounds_are_inclusive(client, db, headers):
    h = headers(await make_admin(db))
    made = {}
    for day in (1, 2, 3):
        group = await make_group(db, f"Day {day}")
        group.created_at = datetime(2026, 3, day, 12, 0, 0)
        db.add(group)
        made[day] = group
    await db.commit()
    mine = {group.id for group in made.values()}

    async def ids(params):
        return _ids(await client.get(ROOT, params={**params, "page_size": 200}, headers=h)) & mine

    assert await ids({"created_at_from": "2026-03-02T12:00:00Z"}) == {made[2].id, made[3].id}
    assert await ids({"created_at_to": "2026-03-02T12:00:00Z"}) == {made[1].id, made[2].id}
    assert await ids({"created_at_from": "2026-03-02T12:00:00Z", "created_at_to": "2026-03-02T12:00:00Z"}) == {made[2].id}
    # an offset is the same instant in UTC
    assert await ids({"created_at_from": "2026-03-03T14:00:00+02:00"}) == {made[3].id}
