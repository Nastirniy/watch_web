"""Filters of the post lists (GET /posts, GET /search/posts and the posts of a unit): group_ids (posts at or below
any of the groups, any kind), corps_ids / brigade_ids (any of; the singles are not filters: 422 extra_forbidden),
every field given holding; user_count_from / user_count_to (inclusive). The group fields follow the owner rule of scope
filters (2026-11-28): the groups the caller may be told of (scope_group.view covering it, or post.view on one path with
it) stay, the others are dropped; a field with none of them, unknown ids alike, answers 403 filter_outside_scope."""
import pytest

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.general import Permissions, UserType
from app.backend.enums.routes import BrigadeRoutes, CorpsRoutes, PostRoutes, SearchRoutes
from tests.helpers import assign, make_admin, make_group, make_post, make_role, make_user

POSTS = V1.path(PostRoutes.ROOT)
SEARCH_POSTS = V1.path(SearchRoutes.POSTS)


def _url(search: bool) -> str:
    return SEARCH_POSTS if search else POSTS


def _ids(response, search: bool) -> set:
    assert response.status_code == 200, response.text
    body = response.json()
    if search:
        assert body["total"] == len(body["items"])
        return {item["id"] for item in body["items"]}
    return {item["id"] for item in body}


async def _structure(db):
    """corps 1 > brigade 10 > post a; corps 1 > post b; corps 2 > brigade 20 > post e; sector > subsector > post c;
    post d at the root"""
    corps = await make_group(db, name="Corps 1", kind="corps")
    brigade = await make_group(db, name="Brigade 10", parent_id=corps.id, kind="brigade")
    corps2 = await make_group(db, name="Corps 2", kind="corps")
    brigade2 = await make_group(db, name="Brigade 20", parent_id=corps2.id, kind="brigade")
    sector = await make_group(db, name="Sector")
    subsector = await make_group(db, name="Subsector", parent_id=sector.id)
    a = await make_post(db, group_id=brigade.id)
    b = await make_post(db, group_id=corps.id)
    c = await make_post(db, group_id=subsector.id)
    d = await make_post(db)
    e = await make_post(db, group_id=brigade2.id)
    return {"corps": corps, "brigade": brigade, "corps2": corps2, "brigade2": brigade2, "sector": sector,
            "subsector": subsector, "a": a, "b": b, "c": c, "d": d, "e": e}


@pytest.mark.parametrize("search", [False, True])
async def test_group_ids_any_of_at_or_below(client, db, headers, search):
    h = headers(await make_admin(db))
    s = await _structure(db)
    # a plain group lists the posts of its subgroups; a unit id is a group too (any kind)
    assert _ids(await client.get(_url(search), params={"group_ids": [s["sector"].id]}, headers=h), search) == {s["c"].id}
    assert _ids(await client.get(_url(search), params={"group_ids": [s["sector"].id, s["brigade"].id]}, headers=h),
                search) == {s["a"].id, s["c"].id}
    assert _ids(await client.get(_url(search), params={"group_ids": [s["corps"].id]}, headers=h),
                search) == {s["a"].id, s["b"].id}


@pytest.mark.parametrize("search", [False, True])
async def test_group_ids_unknown_is_outside_every_callers_rights(client, db, headers, search):
    """Alone 403 filter_outside_scope (never confirms whether it exists), next to a known group dropped"""
    h = headers(await make_admin(db))
    s = await _structure(db)
    response = await client.get(_url(search), params={"group_ids": [987654]}, headers=h)
    assert response.status_code == 403 and response.json()["code"] == "filter_outside_scope", response.text
    assert _ids(await client.get(_url(search), params={"group_ids": [987654, s["sector"].id]}, headers=h),
                search) == {s["c"].id}


@pytest.mark.parametrize("search", [False, True])
async def test_group_ids_intersect_with_the_unit_filters(client, db, headers, search):
    h = headers(await make_admin(db))
    s = await _structure(db)
    params = {"group_ids": [s["brigade"].id, s["sector"].id], "corps_ids": [s["corps"].id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == {s["a"].id}
    params = {"group_ids": [s["sector"].id], "brigade_ids": [s["brigade"].id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == set()


@pytest.mark.parametrize("search", [False, True])
async def test_corps_ids_any_of(client, db, headers, search):
    h = headers(await make_admin(db))
    s = await _structure(db)
    params = {"corps_ids": [s["corps"].id, s["corps2"].id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == {s["a"].id, s["b"].id, s["e"].id}
    # a known id of another kind or a plain group: nothing (never an error for a caller who may name it)
    for wrong in (s["brigade"].id, s["sector"].id):
        assert _ids(await client.get(_url(search), params={"corps_ids": [wrong]}, headers=h), search) == set()


@pytest.mark.parametrize("search", [False, True])
async def test_brigade_ids_any_of_and_with_corps(client, db, headers, search):
    h = headers(await make_admin(db))
    s = await _structure(db)
    params = {"brigade_ids": [s["brigade"].id, s["brigade2"].id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == {s["a"].id, s["e"].id}
    params = {"brigade_ids": [s["brigade"].id, s["brigade2"].id], "corps_ids": [s["corps"].id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == {s["a"].id}
    assert _ids(await client.get(_url(search), params={"brigade_ids": [s["corps"].id]}, headers=h), search) == set()


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("field", ["group_ids", "corps_ids", "brigade_ids"])
async def test_a_foreign_group_is_dropped_and_alone_refused(client, db, headers, search, field):
    """A viewer of corps 1 names corps 2's brigade, corps 2 itself or an unknown id: next to its own id dropped (the
    list equals the own-only one), alone 403 filter_outside_scope with one body for all of them"""
    s = await _structure(db)
    viewer = await make_user(db, user_type=UserType.ANALYST)
    await assign(db, viewer, await make_role(db, [Permissions.POST_VIEW, Permissions.SCOPE_GROUP_VIEW]),
                 Node.group(s["corps"].id))
    foreign = {"group_ids": s["sector"].id, "corps_ids": s["corps2"].id, "brigade_ids": s["brigade2"].id}[field]
    own = {"group_ids": s["brigade"].id, "corps_ids": s["corps"].id, "brigade_ids": s["brigade"].id}[field]
    alone = _ids(await client.get(_url(search), params={field: [own]}, headers=headers(viewer)), search)
    assert alone
    answers = []
    for value in (foreign, 987654, 0):
        mixed = await client.get(_url(search), params={field: [own, value]}, headers=headers(viewer))
        assert _ids(mixed, search) == alone
        response = await client.get(_url(search), params={field: [value]}, headers=headers(viewer))
        assert response.status_code == 403, response.text
        body = response.json()
        assert body["code"] == "filter_outside_scope" and body["filter_name"] == field
        assert body["missing"] == ["post.view"]
        answers.append(body)
    assert all(answer == answers[0] for answer in answers)


@pytest.mark.parametrize("search", [False, True])
async def test_a_post_viewer_filters_by_the_units_above_its_post(client, db, headers, search):
    """The post records already name them (group_id, corps, brigade): post.view on one path is enough"""
    s = await _structure(db)
    viewer = await make_user(db)
    await assign(db, viewer, await make_role(db, [Permissions.POST_VIEW]), Node.post(s["a"].id))
    for params in ({"corps_ids": [s["corps"].id]}, {"brigade_ids": [s["brigade"].id]},
                   {"group_ids": [s["brigade"].id]}):
        assert _ids(await client.get(_url(search), params=params, headers=headers(viewer)), search) == {s["a"].id}
    response = await client.get(_url(search), params={"corps_ids": [s["corps2"].id]}, headers=headers(viewer))
    assert response.status_code == 403 and response.json()["code"] == "filter_outside_scope"


@pytest.mark.parametrize("search", [False, True])
async def test_post_view_at_a_group_filters_by_a_subgroup(client, db, headers, search):
    """post.view at the sector without scope_group.view: its subsector lies on the path, it is named"""
    s = await _structure(db)
    viewer = await make_user(db)
    await assign(db, viewer, await make_role(db, [Permissions.POST_VIEW]), Node.group(s["sector"].id))
    assert _ids(await client.get(_url(search), params={"group_ids": [s["subsector"].id]}, headers=headers(viewer)),
                search) == {s["c"].id}
    assert _ids(await client.get(_url(search), params={"group_ids": [s["subsector"].id, s["brigade"].id]},
                                 headers=headers(viewer)), search) == {s["c"].id}


@pytest.mark.parametrize("search", [False, True])
async def test_user_view_does_not_name_groups_on_post_lists(client, db, headers, search):
    """user.view at corps 2 (no post.view there) names corps 2 on user lists, not on post lists: outside, 403"""
    s = await _structure(db)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [Permissions.POST_VIEW]), Node.post(s["a"].id))
    await assign(db, caller, await make_role(db, [Permissions.USER_VIEW]), Node.group(s["corps2"].id))
    for field, value in (("group_ids", s["corps2"].id), ("corps_ids", s["corps2"].id),
                         ("brigade_ids", s["brigade2"].id)):
        response = await client.get(_url(search), params={field: [value]}, headers=headers(caller))
        assert response.status_code == 403 and response.json()["code"] == "filter_outside_scope", response.text


@pytest.mark.parametrize("search", [False, True])
async def test_an_archived_group_stays_a_filter(client, db, headers, search):
    """An archived group is still a known group the caller may be told of: it filters; its archived post shows only
    with include_deleted"""
    admin = await make_admin(db)
    h = headers(admin)
    s = await _structure(db)
    for row in (s["c"], s["subsector"]):
        row.is_deleted = True
        db.add(row)
    await db.commit()
    params = {"group_ids": [s["subsector"].id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == set()
    assert _ids(await client.get(_url(search), params={**params, "include_deleted": "true"}, headers=h),
                search) == {s["c"].id}
    assert _ids(await client.get(_url(search), params={"group_ids": [s["sector"].id], "include_deleted": "true"},
                                 headers=h), search) == {s["c"].id}


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name", ["corps_id", "brigade_id", "group_id"])
async def test_a_single_is_not_a_filter(client, db, headers, search, name):
    """The singles were replaced by the plurals: like any parameter the list does not know, 422 extra_forbidden"""
    h = headers(await make_admin(db))
    group = await make_group(db, kind="corps")
    response = await client.get(_url(search), params={name: group.id}, headers=h)
    assert response.status_code == 422, response.text
    assert [(item["code"], item["parameter"]) for item in response.json()["errors"]] == [("extra_forbidden", name)]


@pytest.mark.parametrize("search", [False, True])
async def test_user_count_bounds_are_inclusive(client, db, headers, search):
    h = headers(await make_admin(db))
    empty, one, three = await make_post(db), await make_post(db), await make_post(db)
    await make_user(db, post_id=one.id)
    for _ in range(3):
        await make_user(db, post_id=three.id)
    mine = {empty.id, one.id, three.id}

    async def ids(params):
        return _ids(await client.get(_url(search), params={**params, "page_size": 200}, headers=h), search) & mine

    assert await ids({"user_count_from": 1}) == {one.id, three.id}
    assert await ids({"user_count_to": 1}) == {empty.id, one.id}
    assert await ids({"user_count_from": 1, "user_count_to": 1}) == {one.id}
    assert await ids({"user_count_from": 3, "user_count_to": 3}) == {three.id}
    response = await client.get(_url(search), params={"user_count_from": -1}, headers=h)
    assert response.status_code == 422, response.text


async def test_unit_posts_take_the_plural_filters_and_the_guard(client, db, headers):
    h = headers(await make_admin(db))
    s = await _structure(db)
    corps_posts = V1.path(CorpsRoutes.CORPS_POSTS, corps_id=s["corps"].id)
    assert _ids(await client.get(corps_posts, params={"brigade_ids": [s["brigade"].id, s["brigade2"].id]}, headers=h),
                False) == {s["a"].id}
    assert _ids(await client.get(corps_posts, params={"group_ids": [s["sector"].id]}, headers=h), False) == set()
    response = await client.get(corps_posts, params={"corps_id": s["corps"].id}, headers=h)
    assert response.status_code == 422 and response.json()["errors"][0]["code"] == "extra_forbidden"

    viewer = await make_user(db, user_type=UserType.ANALYST)
    await assign(db, viewer, await make_role(db, [Permissions.POST_VIEW, Permissions.SCOPE_GROUP_VIEW]),
                 Node.group(s["corps"].id))
    brigade_posts = V1.path(BrigadeRoutes.BRIGADE_POSTS, brigade_id=s["brigade"].id)
    for path in (corps_posts, brigade_posts):
        response = await client.get(path, params={"group_ids": [s["sector"].id]}, headers=headers(viewer))
        assert response.status_code == 403, response.text
        assert response.json()["code"] == "filter_outside_scope"
        mixed = await client.get(path, params={"group_ids": [s["sector"].id, s["brigade"].id]}, headers=headers(viewer))
        assert _ids(mixed, False) == {s["a"].id}


async def test_brigade_posts_with_its_own_unit_in_the_filters(client, db, headers):
    """The brigade's own unit in corps_ids / group_ids keeps its posts; a corps elsewhere (named, inside the
    caller's rights) gives nothing; a foreign one next to the own one is dropped"""
    s = await _structure(db)
    viewer = await make_user(db, user_type=UserType.ANALYST)
    await assign(db, viewer, await make_role(db, [Permissions.POST_VIEW, Permissions.SCOPE_GROUP_VIEW]),
                 Node.group(s["corps"].id))
    h = headers(viewer)
    brigade_posts = V1.path(BrigadeRoutes.BRIGADE_POSTS, brigade_id=s["brigade"].id)
    for params in ({"corps_ids": [s["corps"].id]}, {"group_ids": [s["brigade"].id]}, {"group_ids": [s["corps"].id]},
                   {"brigade_ids": [s["brigade"].id], "corps_ids": [s["corps"].id]},
                   {"corps_ids": [s["corps"].id, s["corps2"].id]}):
        assert _ids(await client.get(brigade_posts, params=params, headers=h), False) == {s["a"].id}, params
    admin = headers(await make_admin(db))
    assert _ids(await client.get(brigade_posts, params={"corps_ids": [s["corps2"].id]}, headers=admin), False) == set()
    refused = await client.get(brigade_posts, params={"corps_ids": [s["corps2"].id]}, headers=h)
    assert refused.status_code == 403 and refused.json()["code"] == "filter_outside_scope", refused.text


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name", ["name_contains", "code_contains", "region_contains", "city_contains",
                                  "description_contains"])
async def test_contains_filters_follow_the_free_text_rule(client, db, headers, search, name):
    h = headers(await make_admin(db))
    response = await client.get(_url(search), params={name: "a\u0007b"}, headers=h)
    assert response.status_code == 422, response.text
    assert [(item["code"], item["parameter"]) for item in response.json()["errors"]] == [("text_control_character", name)]
