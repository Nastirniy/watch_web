"""Filters of the user lists (GET /users and GET /search/users): post_ids, group_ids (any kind), corps_ids and
brigade_ids (any of; the home post there or a role assignment at a live node there, chosen by membership; every field
given holding), role_ids (users holding any of the roles, a condition of its own), last_activity_from / to (inclusive).
The singles post_id, corps_id, brigade_id are not filters any more (422 extra_forbidden). The scope fields follow the
owner rule of scope filters (2026-11-28) with the user records: a post where user.view is in effect, a group the caller
may be told of (scope_group.view covering it, or user.view on one path with it) stays, the others are dropped; a field
with none of them, unknown ids alike, answers 403 filter_outside_scope with one body."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import SearchRoutes, UserRoutes
from app.backend.models.user import UserSession
from tests.helpers import assign, make_admin, make_group, make_post, make_role, make_user

USERS = V1.path(UserRoutes.ROOT)
SEARCH_USERS = V1.path(SearchRoutes.USERS)
PATHS = [pytest.param(USERS, id="list"), pytest.param(SEARCH_USERS, id="search")]
UNKNOWN = 987654


def _ids(response) -> set:
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["items"] if isinstance(body, dict) else body
    if isinstance(body, dict):
        assert body["total"] == len(items)
    return {item["id"] for item in items}


async def _get(client, path, h, **params) -> set:
    return _ids(await client.get(path, params={"page_size": 200, **params}, headers=h))


def _refused(response, filter_name: str) -> dict:
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["code"] == "filter_outside_scope", body
    assert body["filter_name"] == filter_name
    return body


async def _member(db, post):
    return await make_user(db, post_id=post.id, user_type=UserType.VIEWER)


async def _scene(db):
    """corps C > brigade B > posts p1, p2; corps C > post p0; plain group S > post p3; post p4 at the root; corps D >
    brigade E > post p5. Users at home at p0, p1, p2, p3, p5; assigned-only users (home p4): a1 at p1, a2 at B, a3 at
    S, a5 at E."""
    corps = await make_group(db, name="Corps C", kind="corps")
    brigade = await make_group(db, name="Brigade B", parent_id=corps.id, kind="brigade")
    plain = await make_group(db, name="Sector S")
    corps_d = await make_group(db, name="Corps D", kind="corps")
    brigade_e = await make_group(db, name="Brigade E", parent_id=corps_d.id, kind="brigade")
    p1, p2 = await make_post(db, group_id=brigade.id), await make_post(db, group_id=brigade.id)
    p0, p3 = await make_post(db, group_id=corps.id), await make_post(db, group_id=plain.id)
    p4, p5 = await make_post(db), await make_post(db, group_id=brigade_e.id)
    home = {name: await _member(db, post) for name, post in
            (("p0", p0), ("p1", p1), ("p2", p2), ("p3", p3), ("p5", p5))}
    role = await make_role(db, [P.OBSERVATION_VIEW])
    assigned = {}
    for name, node in (("a1", Node.post(p1.id)), ("a2", Node.group(brigade.id)), ("a3", Node.group(plain.id)),
                       ("a5", Node.group(brigade_e.id))):
        assigned[name] = await _member(db, p4)
        await assign(db, assigned[name], role, node)
    return dict(C=corps, B=brigade, S=plain, D=corps_d, E=brigade_e, p0=p0, p1=p1, p2=p2, p3=p3, p4=p4, p5=p5,
                home=home, assigned=assigned)


def _u(s, *names) -> set:
    return {(s["home"].get(name) or s["assigned"][name]).id for name in names}


# ----------------------------------------------------------------- each field, any of
@pytest.mark.parametrize("path", PATHS)
async def test_post_ids_any_of(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _scene(db)
    assert await _get(client, path, h, post_ids=[s["p1"].id, s["p3"].id]) == _u(s, "p1", "p3", "a1")
    assert await _get(client, path, h, post_ids=[s["p1"].id, s["p3"].id], membership="home") == _u(s, "p1", "p3")
    assert await _get(client, path, h, post_ids=[s["p1"].id], membership="assigned") == _u(s, "a1")


@pytest.mark.parametrize("path", PATHS)
async def test_group_ids_any_kind(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _scene(db)
    assert await _get(client, path, h, group_ids=[s["S"].id]) == _u(s, "p3", "a3")
    assert await _get(client, path, h, group_ids=[s["B"].id]) == _u(s, "p1", "p2", "a1", "a2")
    assert await _get(client, path, h, group_ids=[s["S"].id, s["B"].id]) == _u(s, "p1", "p2", "p3", "a1", "a2", "a3")
    assert await _get(client, path, h, group_ids=[s["C"].id]) == _u(s, "p0", "p1", "p2", "a1", "a2")
    assert await _get(client, path, h, group_ids=[s["C"].id], membership="home") == _u(s, "p0", "p1", "p2")
    assert await _get(client, path, h, group_ids=[s["S"].id], membership="assigned") == _u(s, "a3")


@pytest.mark.parametrize("path", PATHS)
async def test_corps_ids_any_of(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _scene(db)
    assert await _get(client, path, h, corps_ids=[s["C"].id]) == _u(s, "p0", "p1", "p2", "a1", "a2")
    assert await _get(client, path, h, corps_ids=[s["C"].id, s["D"].id]) == _u(s, "p0", "p1", "p2", "p5", "a1", "a2",
                                                                              "a5")
    assert await _get(client, path, h, corps_ids=[s["S"].id, s["B"].id]) == set()     # ids of another kind


@pytest.mark.parametrize("path", PATHS)
async def test_brigade_ids_any_of(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _scene(db)
    assert await _get(client, path, h, brigade_ids=[s["B"].id, s["E"].id]) == _u(s, "p1", "p2", "p5", "a1", "a2", "a5")
    assert await _get(client, path, h, brigade_ids=[s["B"].id, s["E"].id], membership="home") == _u(s, "p1", "p2", "p5")
    assert await _get(client, path, h, brigade_ids=[s["C"].id]) == set()


@pytest.mark.parametrize("path", PATHS)
async def test_every_field_given_holds(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _scene(db)
    assert await _get(client, path, h, corps_ids=[s["C"].id], post_ids=[s["p1"].id, s["p5"].id]) == _u(s, "p1", "a1")
    assert await _get(client, path, h, group_ids=[s["C"].id], brigade_ids=[s["B"].id, s["E"].id]) == _u(
        s, "p1", "p2", "a1", "a2")


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("name", ["post_id", "corps_id", "brigade_id", "group_id", "role_id"])
async def test_a_single_is_not_a_filter(client, db, headers, path, name):
    """The singles were replaced by the plurals: like any parameter the list does not know, 422 extra_forbidden"""
    h = headers(await make_admin(db))
    group = await make_group(db, kind="corps")
    response = await client.get(path, params={name: group.id}, headers=h)
    assert response.status_code == 422, response.text
    assert [(item["code"], item["parameter"]) for item in response.json()["errors"]] == [("extra_forbidden", name)]


# ----------------------------------------------------------------- the scope rule
async def _limited(db, s):
    """user.view at brigade B only: posts p1, p2; B and C on its path"""
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.USER_VIEW]), Node.group(s["B"].id))
    return caller


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("field,own,foreign", [
    ("post_ids", ["p1"], ["p5", "p3", "p4"]),
    ("group_ids", ["B", "C"], ["S", "E", "D"]),
    ("corps_ids", ["C"], ["D"]),
    ("brigade_ids", ["B"], ["E"]),
])
async def test_ids_outside_the_rights_are_dropped(client, db, headers, path, field, own, foreign):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    allowed = await _get(client, path, h, **{field: [s[name].id for name in own]})
    assert _u(s, "p1") <= allowed
    mixed = await _get(client, path, h, **{field: [*(s[name].id for name in own), *(s[name].id for name in foreign),
                                                   UNKNOWN, 0, -3]})
    assert mixed == allowed


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("field,foreign", [
    ("post_ids", ["p5", "p3"]), ("group_ids", ["S", "E"]), ("corps_ids", ["D"]), ("brigade_ids", ["E"]),
])
async def test_a_field_wholly_outside_is_refused_with_one_body(client, db, headers, path, field, foreign):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    asked = [[s[name].id for name in foreign], [UNKNOWN], [0], [-1], [s[foreign[0]].id, UNKNOWN]]
    bodies = [_refused(await client.get(path, params={field: ids}, headers=h), field) for ids in asked]
    assert all(body == bodies[0] for body in bodies), bodies
    assert "missing" in bodies[0] and bodies[0]["missing"] == ["user.view"]


@pytest.mark.parametrize("path", PATHS)
async def test_one_field_wholly_outside_refuses_even_when_another_is_inside(client, db, headers, path):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    _refused(await client.get(path, params={"brigade_ids": [s["B"].id], "corps_ids": [s["D"].id]}, headers=h),
             "corps_ids")


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("field,own,foreign", [
    ("post_ids", "p1", "p5"), ("group_ids", "B", "E"), ("corps_ids", "C", "D"), ("brigade_ids", "B", "E"),
])
@pytest.mark.parametrize("membership", ["assigned", "any"])
async def test_a_dropped_id_never_matches_an_assignment(client, db, headers, path, field, own, foreign, membership):
    """x is at home at p1 (in the caller's list) and holds a role at the foreign p5 only. The caller sees p5 itself
    (post.view there, so the assignment answers name it) but holds no user.view there, so p5, E and D are dropped
    from the filter: asking for them next to an id within never lists x through that assignment. An administrator
    asking for the foreign id alone does list x."""
    s = await _scene(db)
    caller = await _limited(db, s)
    await assign(db, caller, await make_role(db, [P.POST_VIEW]), Node.post(s["p5"].id))
    x = await _member(db, s["p1"])
    await assign(db, x, await make_role(db, [P.OBSERVATION_VIEW]), Node.post(s["p5"].id))
    found = await _get(client, path, headers(caller), **{field: [s[own].id, s[foreign].id]}, membership=membership)
    assert found == await _get(client, path, headers(caller), **{field: [s[own].id]}, membership=membership)
    if membership == "assigned":
        assert x.id not in found
    admin = headers(await make_admin(db))
    assert x.id in await _get(client, path, admin, **{field: [s[foreign].id]}, membership="assigned")


@pytest.mark.parametrize("path", PATHS)
async def test_assigned_matches_only_at_nodes_the_caller_may_name(client, db, headers, path):
    """y and z are at home at p1 (in the caller's list); y holds a role only at p0 (under corps C, outside brigade B),
    z only at group G (under C, outside B). The caller (user.view at B) may name C (on one path with B) but neither p0
    nor G: the assignment answers hide both nodes, so filtering by C with membership=assigned must not locate them
    there. An administrator sees them; w, assigned at B itself, stays for the caller."""
    s = await _scene(db)
    caller = await _limited(db, s)
    sibling = await make_group(db, name="Sector G", parent_id=s["C"].id)
    role = await make_role(db, [P.OBSERVATION_VIEW])
    y, z, w = [await _member(db, s["p1"]) for _ in range(3)]
    await assign(db, y, role, Node.post(s["p0"].id))
    await assign(db, z, role, Node.group(sibling.id))
    await assign(db, w, role, Node.group(s["B"].id))
    h = headers(caller)
    for field in ("group_ids", "corps_ids"):
        found = await _get(client, path, h, **{field: [s["C"].id]}, membership="assigned")
        assert w.id in found and not found & {y.id, z.id}, field
    admin = headers(await make_admin(db))
    assert {y.id, z.id, w.id} <= await _get(client, path, admin, corps_ids=[s["C"].id], membership="assigned")
    # the caller's own reading of their assignments hides the same nodes
    for user in (y, z):
        response = await client.get(V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user.id), headers=h)
        assert response.status_code == 200, response.text
        assert [item["node_visible"] for item in response.json()] == [False]


@pytest.mark.parametrize("path", PATHS)
async def test_scope_group_view_names_a_unit_without_user_view_there(client, db, headers, path):
    """A unit inside a subtree where scope_group.view is held stays (node_visible), even off the user.view path"""
    s = await _scene(db)
    caller = await _limited(db, s)
    await assign(db, caller, await make_role(db, [P.SCOPE_GROUP_VIEW]), Node.group(s["D"].id))
    h = headers(caller)
    # named; of the users attached to D only the caller itself is in its list (its own role sits at D)
    assert await _get(client, path, h, corps_ids=[s["D"].id]) == {caller.id}
    assert await _get(client, path, h, corps_ids=[s["D"].id], membership="home") == set()


# ----------------------------------------------------------------- role_ids
async def _role_scene(db):
    """Role R (tree) at p1 (r_post), at the root (r_root), at an archived post (r_dead_post), at an archived group
    (r_dead_group); system role Y (y_system); archived role Z at p1 (z_archived); h_other holds R at p5 but is at home
    at p1"""
    corps = await make_group(db, kind="corps")
    brigade = await make_group(db, parent_id=corps.id, kind="brigade")
    other = await make_group(db, kind="brigade")
    p1, p5 = await make_post(db, group_id=brigade.id), await make_post(db, group_id=other.id)
    dead_post = await make_post(db, group_id=brigade.id)
    dead_group = await make_group(db, parent_id=brigade.id)
    dead_post.is_deleted = True
    dead_group.is_deleted = True
    db.add(dead_post)
    db.add(dead_group)
    await db.commit()
    tree_role = await make_role(db, [P.OBSERVATION_VIEW])
    system_role = await make_role(db, [P.AUDIT_VIEW])
    archived_role = await make_role(db, [P.OBSERVATION_VIEW])
    archived_role.is_deleted = True
    db.add(archived_role)
    await db.commit()
    users = {}
    for name, home, role, node in (
            ("r_post", None, tree_role, Node.post(p1.id)),
            ("r_root", None, tree_role, ROOT),
            ("r_dead_post", None, tree_role, Node.post(dead_post.id)),
            ("r_dead_group", None, tree_role, Node.group(dead_group.id)),
            ("y_system", None, system_role, ROOT),
            ("z_archived", None, archived_role, Node.post(p1.id)),
            ("h_other", p1, tree_role, Node.post(p5.id)),
    ):
        users[name] = await make_user(db, post_id=home.id if home else None, user_type=UserType.SYSTEM_ADMINISTRATOR)
        await assign(db, users[name], role, node)
    return dict(R=tree_role, Y=system_role, Z=archived_role, brigade=brigade, p1=p1, users=users)


def _r(s, *names) -> set:
    return {s["users"][name].id for name in names}


@pytest.mark.parametrize("path", PATHS)
async def test_role_ids_lists_tree_and_system_holders(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _role_scene(db)
    assert await _get(client, path, h, role_ids=[s["R"].id]) == _r(s, "r_post", "r_root", "h_other")
    assert await _get(client, path, h, role_ids=[s["Y"].id]) == _r(s, "y_system")
    assert await _get(client, path, h, role_ids=[s["R"].id, s["Y"].id]) == _r(s, "r_post", "r_root", "h_other",
                                                                              "y_system")


@pytest.mark.parametrize("path", PATHS)
async def test_role_ids_ignore_archived_nodes(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _role_scene(db)
    found = await _get(client, path, h, role_ids=[s["R"].id])
    assert not found & _r(s, "r_dead_post", "r_dead_group")


@pytest.mark.parametrize("path", PATHS)
async def test_role_ids_at_a_live_post_under_an_archived_group_match(client, db, headers, path):
    """The node's own row decides (as membership=assigned): a live post under an archived group still counts, the
    archived group itself does not"""
    h = headers(await make_admin(db))
    group = await make_group(db, kind="brigade")
    post = await make_post(db, group_id=group.id)
    group.is_deleted = True
    db.add(group)
    await db.commit()
    role = await make_role(db, [P.OBSERVATION_VIEW])
    at_post, at_group = (await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR),
                         await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR))
    await assign(db, at_post, role, Node.post(post.id))
    await assign(db, at_group, role, Node.group(group.id))
    assert await _get(client, path, h, role_ids=[role.id]) == {at_post.id}


@pytest.mark.parametrize("path", PATHS)
async def test_an_archived_or_unknown_role_matches_nothing(client, db, headers, path):
    h = headers(await make_admin(db))
    s = await _role_scene(db)
    assert await _get(client, path, h, role_ids=[s["Z"].id]) == set()
    assert await _get(client, path, h, role_ids=[UNKNOWN]) == set()
    assert await _get(client, path, h, role_ids=[0]) == set()
    assert await _get(client, path, h, role_ids=[s["Z"].id, s["Y"].id, UNKNOWN]) == _r(s, "y_system")


@pytest.mark.parametrize("path", PATHS)
async def test_role_ids_never_combine_with_the_node_filters(client, db, headers, path):
    """role_ids and brigade_ids are two conditions: h_other is at home in the brigade and holds R elsewhere"""
    h = headers(await make_admin(db))
    s = await _role_scene(db)
    assert await _get(client, path, h, role_ids=[s["R"].id], brigade_ids=[s["brigade"].id]) == _r(s, "r_post", "h_other")
    assert await _get(client, path, h, role_ids=[s["R"].id], brigade_ids=[s["brigade"].id], membership="home") == _r(
        s, "h_other")


@pytest.mark.parametrize("path", PATHS)
async def test_role_ids_need_no_role_view_and_never_widen(client, db, headers, path):
    """The roles of every listed user are readable with user.view (GET /users/{id}/assignments): the filter only
    narrows the caller's list, an unknown or foreign role is no 403"""
    s = await _role_scene(db)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.USER_VIEW]), Node.post(s["p1"].id))
    h = headers(caller)
    assert await _get(client, path, h, role_ids=[s["R"].id]) == _r(s, "h_other")
    assert await _get(client, path, h, role_ids=[s["Y"].id]) == set()
    assert await _get(client, path, h, role_ids=[UNKNOWN]) == set()


# ----------------------------------------------------------------- last activity
@pytest.mark.parametrize("path", PATHS)
async def test_last_activity_bounds_are_inclusive(client, db, headers, path):
    h = headers(await make_admin(db))
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
    times = [base - timedelta(seconds=30 * i) for i in range(3)]        # newest first
    users = []
    for at in times:
        user = await make_user(db)
        db.add(UserSession(id=uuid.uuid4().hex, user_id=user.id, expires_at=base + timedelta(hours=8),
                           last_activity=at, created_at=at))
        await db.commit()
        users.append(user.id)
    never = (await make_user(db)).id

    def iso(at):
        return at.isoformat()

    assert await _get(client, path, h, last_activity_from=iso(times[1]), last_activity_to=iso(times[1])) == {users[1]}
    found = await _get(client, path, h, last_activity_from=iso(times[2]), last_activity_to=iso(times[1]))
    assert found == {users[1], users[2]}
    assert never not in await _get(client, path, h, last_activity_to=iso(times[0]))
    assert users[0] in await _get(client, path, h, last_activity_from=iso(times[0]))
    assert users[1] not in await _get(client, path, h, last_activity_from=iso(times[0]))
