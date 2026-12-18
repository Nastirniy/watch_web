"""The scoped view of the audit log (part 6, task 6): audit.view_scope (tree level) reads the rows of the posts where
it is in effect and of the groups inside the subtrees where it is held; rows at the root only with it held at the
root; rows without a scope (system rows) never. The device fields (ip_address, user_agent, session_id, request_url)
stay with audit.view. An entry that exists outside the caller's scope is 403 audit_entry_access_denied; the scope
filters (post_ids, group_ids, corps_ids, brigade_ids) follow the owner rule of 2026-11-28 (see the filters section)."""
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.roles.builtin import BUILTIN_ROLES
from app.backend.auth.roles.user_types import USER_TYPES, boundary
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.bootstrap.permissions import PERMISSION_LEVELS, PERMISSION_META
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import BuiltinRole, PermissionLevel, Permissions, RoleKind, UserType
from app.backend.enums.routes import AuditRoutes
from app.backend.models.role import Permission
from tests.audit.helpers import add_audit_row
from tests.helpers import assign, builtin_role, make_admin, make_group, make_post, make_role, make_user

pytestmark = pytest.mark.raw_audit_rows      # rows written by hand (tests/conftest.py events_follow_audit)

ENTRIES = V1.path(AuditRoutes.ROOT)
EVENTS = V1.path(AuditRoutes.EVENTS)
DEVICE = ("ip_address", "user_agent", "session_id", "request_url")


def _entry(audit_id: int) -> str:
    return V1.path(AuditRoutes.ENTRY_BY_ID, audit_id=audit_id)


async def _administrator(db, node: Node):
    """A user of type administrator holding the built-in administrator role at node"""
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, user, await builtin_role(db, BuiltinRole.ADMINISTRATOR), node)
    return user


def _group_row(group, kind: str):
    return AuditEvent.SCOPE_GROUP_UPDATE, {"group_name": group.name, "group_kind": kind}


async def _dataset(db):
    """corps C > brigade B > posts P1, P2; corps C > post P0; a row at each node, at the root and without a scope"""
    corps = await make_group(db, name="Corps C", kind="corps")
    brigade = await make_group(db, name="Brigade B", parent_id=corps.id, kind="brigade")
    p1 = await make_post(db, group_id=brigade.id)
    p2 = await make_post(db, group_id=brigade.id)
    p0 = await make_post(db, group_id=corps.id)

    async def post_row(post, **columns):
        return await add_audit_row(db, AuditEvent.POST_UPDATE, {"post_name": post.name, "post_code": post.code},
                             scope=Node.post(post.id), resource_id=post.id, **columns)

    rows = {
        "p1": await post_row(p1, ip_address="10.0.0.1", user_agent="agent", session_id="sess-p1",
                             request_url="http://test/p1", request_id="ab" * 16),
        "p2": await post_row(p2),
        "p0": await post_row(p0),
        "b": await add_audit_row(db, *_group_row(brigade, "brigade"), scope=Node.group(brigade.id), resource_id=brigade.id),
        "c": await add_audit_row(db, *_group_row(corps, "corps"), scope=Node.group(corps.id), resource_id=corps.id),
        "root": await add_audit_row(db, AuditEvent.USER_UPDATE, {"username": "nobody"}, scope=ROOT),
        "system": await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Red"}, resource_id=77),
    }
    return {"corps": corps, "brigade": brigade, "p1": p1, "p2": p2, "p0": p0, "rows": rows}


async def _names(client, h, data, **params) -> set:
    response = await client.get(ENTRIES, params={"page_size": 200, **params}, headers=h)
    assert response.status_code == 200, response.text
    names = {row.id: name for name, row in data["rows"].items()}
    return {names[entry["id"]] for entry in response.json()}


# ---------------------------------------------------------------- what is visible

async def test_brigade_admin_sees_rows_of_its_posts_and_groups(client, db, headers):
    data = await _dataset(db)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    assert await _names(client, h, data) == {"p1", "p2", "b"}
    # the catalog is readable with the scoped view too
    assert (await client.get(EVENTS, headers=h)).status_code == 200


async def test_root_grant_sees_every_scoped_row_but_no_system_row(client, db, headers):
    data = await _dataset(db)
    h = headers(await _administrator(db, ROOT))
    assert await _names(client, h, data) == {"p1", "p2", "p0", "b", "c", "root"}
    denied = await client.get(_entry(data["rows"]["system"].id), headers=h)
    assert denied.status_code == 403 and denied.json()["code"] == "audit_entry_access_denied"


async def test_system_view_still_sees_every_row(client, db, headers):
    data = await _dataset(db)
    h = headers(await make_admin(db))
    assert await _names(client, h, data) == set(data["rows"])


async def test_device_fields_are_null_without_audit_view(client, db, headers):
    data = await _dataset(db)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    row = data["rows"]["p1"]
    listed = {e["id"]: e for e in (await client.get(ENTRIES, headers=h)).json()}
    one = (await client.get(_entry(row.id), headers=h)).json()
    for entry in (listed[row.id], one):
        assert {key: entry[key] for key in DEVICE} == {key: None for key in DEVICE}
        assert entry["request_id"] == "ab" * 16      # not a device field
    # the session filter needs the device fields: it matches nothing
    assert await _names(client, h, data, session_id="sess-p1") == set()

    system = (await client.get(_entry(row.id), headers=headers(await make_admin(db)))).json()
    assert system["ip_address"] == "10.0.0.1" and system["session_id"] == "sess-p1"


async def test_entry_outside_scope_is_403(client, db, headers):
    data = await _dataset(db)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    assert (await client.get(_entry(data["rows"]["p1"].id), headers=h)).status_code == 200
    assert (await client.get(_entry(data["rows"]["b"].id), headers=h)).status_code == 200
    for name in ("p0", "c", "root", "system"):
        audit_id = data["rows"][name].id
        response = await client.get(_entry(audit_id), headers=h)
        assert response.status_code == 403, (name, response.text)
        body = response.json()
        assert body["code"] == "audit_entry_access_denied" and body["audit_id"] == audit_id
        assert body["required"] == {"all": [], "any": ["audit.view", "audit.view_scope"], "at_root": []}
        assert body["missing"] == ["audit.view", "audit.view_scope"]
    # a row that does not exist stays 404
    missing = await client.get(_entry(max(row.id for row in data["rows"].values()) + 1000), headers=h)
    assert missing.status_code == 404 and missing.json()["code"] == "audit_entry_not_found"


async def test_archived_post_rows_stay_visible_through_the_group_grant(client, db, headers):
    data = await _dataset(db)
    p2 = data["p2"]
    p2.is_deleted = True
    db.add(p2)
    await db.commit()
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    assert await _names(client, h, data) == {"p1", "p2", "b"}
    assert (await client.get(_entry(data["rows"]["p2"].id), headers=h)).status_code == 200


async def test_a_grant_on_an_archived_post_applies_nowhere(client, db, headers):
    data = await _dataset(db)
    h = headers(await _administrator(db, Node.post(data["p2"].id)))
    assert await _names(client, h, data) == {"p2"}
    p2 = data["p2"]
    p2.is_deleted = True
    db.add(p2)
    await db.commit()
    response = await client.get(ENTRIES, headers=h)
    assert response.status_code == 403 and response.json()["code"] == "permission_denied"


# ---------------------------------------------------------------- filters (owner rule 2026-11-28)
# post_ids, group_ids, corps_ids, brigade_ids of a scoped reader: the ids within its rights stay (a post where
# audit.view_scope is in effect; a group node_named with audit.view_scope: inside a subtree where scope_group.view is
# held, or on one path with a node where audit.view_scope is held), the others are dropped silently; a field with none
# inside answers 403 filter_outside_scope, one body whatever the ids. The rows stay those visibility_of allows. The
# system view (audit.view) follows the same rule: every known post and group is within, an unknown, 0 or negative id
# is outside (dropped beside a known one, 403 alone). user_ids and resource_ids only narrow.

UNKNOWN = 987654


def _refused(response, filter_name: str, permission: str = "audit.view_scope") -> dict:
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["code"] == "filter_outside_scope" and body["filter_name"] == filter_name, body
    assert body["missing"] == [permission]
    return body


async def _foreign(db, data):
    """corps D > brigade E > post p5 with a row at p5, outside the brigade administrator's scope"""
    corps_d = await make_group(db, name="Corps D", kind="corps")
    brigade_e = await make_group(db, name="Brigade E", parent_id=corps_d.id, kind="brigade")
    p5 = await make_post(db, group_id=brigade_e.id)
    data["rows"]["p5"] = await add_audit_row(db, AuditEvent.POST_UPDATE, {"post_name": p5.name, "post_code": p5.code},
                                       scope=Node.post(p5.id), resource_id=p5.id)
    data.update(D=corps_d, E=brigade_e, p5=p5)


async def test_post_ids_any_of_and_outside_ones_dropped(client, db, headers):
    data = await _dataset(db)
    await _foreign(db, data)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    assert await _names(client, h, data, post_ids=[data["p1"].id]) == {"p1"}
    allowed = await _names(client, h, data, post_ids=[data["p1"].id, data["p2"].id])
    assert allowed == {"p1", "p2"}
    mixed = await _names(client, h, data, post_ids=[data["p1"].id, data["p2"].id, data["p0"].id, data["p5"].id,
                                                    UNKNOWN, 0, -3])
    assert mixed == allowed


@pytest.mark.parametrize("field,own,expected", [
    ("group_ids", ["brigade"], {"p1", "p2", "b"}),
    ("brigade_ids", ["brigade"], {"p1", "p2", "b"}),
    # the corps lies on the path of the grant: within, and it narrows to the rows the caller reads (never c or p0)
    ("group_ids", ["corps"], {"p1", "p2", "b"}),
    ("corps_ids", ["corps"], {"p1", "p2", "b"}),
])
async def test_group_fields_keep_ids_within_and_drop_the_others(client, db, headers, field, own, expected):
    data = await _dataset(db)
    await _foreign(db, data)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    allowed = await _names(client, h, data, **{field: [data[name].id for name in own]})
    assert allowed == expected
    foreign = "E" if field == "brigade_ids" else "D"
    mixed = await _names(client, h, data, **{field: [*(data[name].id for name in own), data[foreign].id, UNKNOWN,
                                                     0, -3]})
    assert mixed == allowed


@pytest.mark.parametrize("field,foreign", [("post_ids", ["p5", "p0"]), ("group_ids", ["D"]), ("corps_ids", ["D"]),
                                           ("brigade_ids", ["E"])])
async def test_a_field_wholly_outside_is_refused_with_one_body(client, db, headers, field, foreign):
    data = await _dataset(db)
    await _foreign(db, data)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    asked = [[data[name].id for name in foreign], [UNKNOWN], [0], [-1], [data[foreign[0]].id, UNKNOWN]]
    bodies = [_refused(await client.get(ENTRIES, params={field: ids}, headers=h), field) for ids in asked]
    assert all(body == bodies[0] for body in bodies), bodies
    assert str(data[foreign[0]].id) not in bodies[0]["detail"]


async def test_one_field_wholly_outside_refuses_even_when_another_is_inside(client, db, headers):
    data = await _dataset(db)
    await _foreign(db, data)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    _refused(await client.get(ENTRIES, params={"post_ids": [data["p1"].id], "corps_ids": [data["D"].id]}, headers=h),
             "corps_ids")


async def test_a_group_the_caller_sees_stays_but_shows_only_its_audit_rows(client, db, headers):
    """scope_group.view at the root names corps D (within), audit.view_scope only at brigade B: D gives nothing, the
    corps C gives only B's rows. No filter reaches a row outside visibility_of."""
    data = await _dataset(db)
    await _foreign(db, data)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [Permissions.AUDIT_VIEW_SCOPE]), Node.group(data["brigade"].id))
    await assign(db, caller, await make_role(db, [Permissions.SCOPE_GROUP_VIEW]), ROOT)
    h = headers(caller)
    assert await _names(client, h, data, corps_ids=[data["D"].id]) == set()
    assert await _names(client, h, data, group_ids=[data["corps"].id, data["D"].id]) == {"p1", "p2", "b"}
    assert await _names(client, h, data, brigade_ids=[data["E"].id]) == set()
    # posts follow audit.view_scope alone: p5 is outside
    _refused(await client.get(ENTRIES, params={"post_ids": [data["p5"].id]}, headers=h), "post_ids")


async def test_a_root_grant_drops_only_unknown_ids(client, db, headers):
    data = await _dataset(db)
    await _foreign(db, data)
    h = headers(await _administrator(db, ROOT))
    assert await _names(client, h, data, corps_ids=[data["corps"].id, UNKNOWN]) == {"p1", "p2", "p0", "b", "c"}
    assert await _names(client, h, data, post_ids=[data["p5"].id, 0]) == {"p5"}
    _refused(await client.get(ENTRIES, params={"group_ids": [UNKNOWN]}, headers=h), "group_ids")


async def test_user_and_resource_ids_only_narrow(client, db, headers):
    """Column-value filters: a value outside the caller's rows gives nothing, never 403"""
    data = await _dataset(db)
    await _foreign(db, data)
    actor = await make_user(db)
    data["rows"]["mine"] = await add_audit_row(db, *_group_row(data["brigade"], "brigade"),
                                         scope=Node.group(data["brigade"].id), user_id=actor.id, resource_id=4711)
    data["rows"]["theirs"] = await add_audit_row(db, *_group_row(data["D"], "corps"), scope=Node.group(data["D"].id),
                                           user_id=actor.id, resource_id=4711)
    h = headers(await _administrator(db, Node.group(data["brigade"].id)))
    assert await _names(client, h, data, user_ids=[actor.id, UNKNOWN]) == {"mine"}
    assert await _names(client, h, data, user_ids=[UNKNOWN]) == set()
    assert await _names(client, h, data, resource_ids=[4711, data["p5"].id]) == {"mine"}
    admin = headers(await make_admin(db))
    assert await _names(client, admin, data, user_ids=[actor.id]) == {"mine", "theirs"}


async def _auditor(db):
    """A user holding audit.view alone, through a system role (no tree grant)"""
    user = await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR)
    await assign(db, user, await make_role(db, [Permissions.AUDIT_VIEW]), ROOT)
    return user


@pytest.mark.parametrize("caller", ["system_administrator", "audit_view_alone"])
async def test_the_system_view_keeps_every_known_id_and_drops_unknown_ones(client, db, headers, caller):
    data = await _dataset(db)
    await _foreign(db, data)
    h = headers(await (make_admin(db) if caller == "system_administrator" else _auditor(db)))
    assert await _names(client, h, data, post_ids=[data["p0"].id, data["p5"].id]) == {"p0", "p5"}
    assert await _names(client, h, data, corps_ids=[data["corps"].id]) == {"p1", "p2", "p0", "b", "c"}
    assert await _names(client, h, data, post_ids=[data["p5"].id, UNKNOWN, 0, -3]) == {"p5"}
    assert await _names(client, h, data, group_ids=[data["D"].id, UNKNOWN, 0, -3]) == {"p5"}
    assert await _names(client, h, data, brigade_ids=[data["E"].id, UNKNOWN]) == {"p5"}
    # a known group of another kind than the field says stays and matches nothing
    assert await _names(client, h, data, corps_ids=[data["E"].id]) == set()


@pytest.mark.parametrize("caller", ["system_administrator", "audit_view_alone"])
@pytest.mark.parametrize("name", ["post_ids", "group_ids", "corps_ids", "brigade_ids"])
async def test_the_system_view_is_refused_when_no_id_names_a_node(client, db, headers, caller, name):
    """An unknown, 0 or negative id alone is outside for the system view too: one body, as for a scoped reader"""
    data = await _dataset(db)
    h = headers(await (make_admin(db) if caller == "system_administrator" else _auditor(db)))
    bodies = [_refused(await client.get(ENTRIES, params={name: ids}, headers=h), name, "audit.view")
              for ids in ([UNKNOWN], [0], [-1], [0, -1, UNKNOWN])]
    assert all(body == bodies[0] for body in bodies), bodies
    assert data["rows"]


@pytest.mark.parametrize("name", ["post_ids", "group_ids", "corps_ids", "brigade_ids"])
async def test_ids_below_one_name_no_node(client, db, headers, name):
    """0 and negative ids name no node (no Node of id 0 is ever built: it used to be a 500): refused for the system
    view and a scoped reader alike"""
    await _dataset(db)
    _refused(await client.get(ENTRIES, params={name: [0, -1]}, headers=headers(await make_admin(db))), name,
             "audit.view")
    h = headers(await _administrator(db, Node.group((await make_group(db, kind="brigade")).id)))
    _refused(await client.get(ENTRIES, params={name: [0, -1]}, headers=h), name)


# ---------------------------------------------------------------- the permission

async def test_new_permission_is_tree_level_and_in_administrator(db):
    name = Permissions.AUDIT_VIEW_SCOPE.value
    assert name == "audit.view_scope"
    assert PERMISSION_LEVELS[name] is PermissionLevel.TREE
    assert name in PERMISSION_META
    assert name in BUILTIN_ROLES[BuiltinRole.ADMINISTRATOR].permissions
    assert name not in BUILTIN_ROLES[BuiltinRole.AUDITOR].permissions
    holders = {user_type for user_type in USER_TYPES if name in boundary(user_type, RoleKind.TREE)}
    assert holders == {UserType.ADMINISTRATOR, UserType.SYSTEM_ADMINISTRATOR}
    assert all(name not in boundary(user_type, RoleKind.SYSTEM) for user_type in USER_TYPES)
    # seeding inserted the row with its level
    row = (await db.exec(select(Permission).where(col(Permission.name) == name))).one()
    assert row.level == PermissionLevel.TREE.value and row.display_name
