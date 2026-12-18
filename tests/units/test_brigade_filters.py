"""GET /brigades/ corps_ids (owner rules 2026-11-28): the brigades of any of the corps; the single corps_id is gone
(422 extra_forbidden). corps_ids names scope entities: the corps within the caller's rights stay (node_named with
scope_group.view, the records the list reads: inside a subtree where scope_group.view is held, or on one path with
a node where it is held), the others are dropped silently; none inside answers 403 filter_outside_scope, one body
whatever the ids (foreign, unknown, 0, negative)."""

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import BrigadeRoutes
from tests.helpers import assign, make_admin, make_group, make_role, make_user

BRIGADES = V1.path(BrigadeRoutes.ROOT)
UNKNOWN = 987654


async def _scene(db):
    """corps C1 > brigades B1, B2; corps C2 > brigade B3; a plain group S"""
    c1 = await make_group(db, name="Corps 1", kind="corps")
    c2 = await make_group(db, name="Corps 2", kind="corps")
    b1 = await make_group(db, name="Brigade 1", parent_id=c1.id, kind="brigade")
    b2 = await make_group(db, name="Brigade 2", parent_id=c1.id, kind="brigade")
    b3 = await make_group(db, name="Brigade 3", parent_id=c2.id, kind="brigade")
    plain = await make_group(db, name="Sector S")
    return dict(C1=c1, C2=c2, B1=b1, B2=b2, B3=b3, S=plain)


async def _limited(db, s):
    """scope_group.view at brigade B1 only: the list shows B1; C1 lies on its path, C2 does not"""
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.SCOPE_GROUP_VIEW]), Node.group(s["B1"].id))
    return caller


async def _listed(client, h, **params) -> set:
    response = await client.get(BRIGADES, params={"page_size": 200, **params}, headers=h)
    assert response.status_code == 200, response.text
    return {brigade["id"] for brigade in response.json()}


def _refused(response) -> dict:
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["code"] == "filter_outside_scope" and body["filter_name"] == "corps_ids", body
    return body


def _ids(s, *names) -> set:
    return {s[name].id for name in names}


async def test_corps_ids_any_of(client, db, headers):
    s = await _scene(db)
    h = headers(await make_admin(db))
    assert await _listed(client, h, corps_ids=[s["C1"].id]) == _ids(s, "B1", "B2")
    assert await _listed(client, h, corps_ids=[s["C1"].id, s["C2"].id]) == _ids(s, "B1", "B2", "B3")
    # a group of another kind gives nothing; the root view drops nothing it knows
    assert await _listed(client, h, corps_ids=[s["B1"].id]) == set()
    assert await _listed(client, h, corps_ids=[s["S"].id]) == set()


async def test_the_single_corps_id_is_not_a_filter(client, db, headers):
    s = await _scene(db)
    response = await client.get(BRIGADES, params={"corps_id": s["C1"].id}, headers=headers(await make_admin(db)))
    assert response.status_code == 422, response.text
    (error,) = response.json()["errors"]
    assert error["parameter"] == "corps_id" and error["code"] == "extra_forbidden"


async def test_a_corps_on_the_path_stays_and_others_are_dropped(client, db, headers):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    assert await _listed(client, h) == _ids(s, "B1")
    allowed = await _listed(client, h, corps_ids=[s["C1"].id])
    assert allowed == _ids(s, "B1")
    mixed = await _listed(client, h, corps_ids=[s["C1"].id, s["C2"].id, UNKNOWN, 0, -3])
    assert mixed == allowed


async def test_corps_ids_wholly_outside_are_refused_with_one_body(client, db, headers):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    asked = [[s["C2"].id], [UNKNOWN], [0], [-1], [s["C2"].id, UNKNOWN]]
    bodies = [_refused(await client.get(BRIGADES, params={"corps_ids": ids}, headers=h)) for ids in asked]
    assert all(body == bodies[0] for body in bodies), bodies
    assert bodies[0]["missing"] == ["scope_group.view"]
    assert str(s["C2"].id) not in bodies[0]["detail"]


async def test_scope_group_view_over_the_corps_keeps_it(client, db, headers):
    """Held at C2 itself: C2 is inside, its brigade listed; C1 stays outside"""
    s = await _scene(db)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.SCOPE_GROUP_VIEW]), Node.group(s["C2"].id))
    h = headers(caller)
    assert await _listed(client, h, corps_ids=[s["C2"].id, s["C1"].id]) == _ids(s, "B3")
    _refused(await client.get(BRIGADES, params={"corps_ids": [s["C1"].id]}, headers=h))


async def test_include_deleted_is_checked_before_the_corps_ids(client, db, headers):
    """As on the other lists: without scope_group.archive, include_deleted answers first, whatever corps_ids holds"""
    s = await _scene(db)
    response = await client.get(BRIGADES, params={"include_deleted": "true", "corps_ids": [UNKNOWN]},
                                headers=headers(await _limited(db, s)))
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "permission_required_for_action", response.json()
