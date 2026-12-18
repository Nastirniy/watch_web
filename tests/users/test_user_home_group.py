"""A user's home node may be a scope group (users.home_group_id): one definition of "covers a user" for a home post,
a home group and no home, in AuthContext and in every route that reads it."""
import dataclasses

import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.api.v1.models.response.auth import UserInfoResponse
from app.backend.api.v1.models.response.users import UserResponse, UserUnitFields
from app.backend.auth.context import AuthContext, UserScope
from app.backend.auth.tree.scope import ROOT, Grant, Node, ScopeTree, home_node
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import BuiltinRole, UserType
from app.backend.enums.general import Permissions as P
from app.backend.enums.routes import (
    AuditRoutes,
    AuthRoutes,
    CertificateRoutes,
    SearchRoutes,
    StatisticsRoutes,
    UserRoutes,
)
from app.backend.filters.user_filter import home_in
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.role_assignment import RoleAssignment
from app.backend.models.user import User
from app.backend.models.user_certificate import UserCertificate
from app.backend.services.audit import home_scope
from app.backend.services.scope.user_units import UserUnits
from app.main import fastapi_app
from tests.helpers import (
    assign,
    builtin_role,
    make_admin,
    make_certificate_bytes,
    make_certificate_row,
    make_group,
    make_role,
    make_user,
)
from tests.users.helpers import make_node_administrator, make_unit_tree

USERS = V1.path(UserRoutes.ROOT)


@pytest.fixture
def events_on(monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)


def _user(user_id: int) -> str:
    return V1.path(UserRoutes.USER_BY_ID, user_id=user_id)


# ---------------------------------------------------------------- the one definition, pure

#        root
#        +-- g:1 (corps)
#        |   +-- g:2 (brigade)
#        |   |   +-- p:7
#        |   +-- p:9
#        +-- g:3
#            +-- p:8
TREE = dict(group_parent={1: None, 2: 1, 3: None}, post_group={7: 2, 8: 3, 9: 1})

COVERS = [
    # grant node, home (post id, group id), covered?
    ("root", (None, None), True),          # no home: at the root only
    ("g:1", (None, None), False),
    ("p:7", (None, None), False),
    ("root", (7, None), True),             # a home post: in effect at the post
    ("g:1", (7, None), True),
    ("g:2", (7, None), True),
    ("p:7", (7, None), True),
    ("g:3", (7, None), False),
    ("p:9", (7, None), False),
    ("root", (None, 1), True),             # a home group: at the group or above it
    ("g:1", (None, 1), True),
    ("g:2", (None, 1), False),             # a grant below the home covers nothing
    ("p:9", (None, 1), False),
    ("p:7", (None, 1), False),
    ("g:3", (None, 1), False),
    ("g:1", (None, 2), True),              # above the home group
    ("g:2", (None, 2), True),
    ("p:7", (None, 2), False),
    ("g:2", (7, 1), True),                 # bad data with both: the post wins
    ("g:1", (9, 2), True),
    ("g:2", (9, 2), False),
]


def _context(grant_key: str, archived_groups=(), archived_posts=()) -> AuthContext:
    tree = ScopeTree(archived_groups=frozenset(archived_groups), archived_posts=frozenset(archived_posts), **TREE)
    grant = Grant(1, "role", "Role", False, Node.parse(grant_key), frozenset({P.USER_VIEW.value}), assignment_id=1)
    return AuthContext(user=User(id=5, username="u", username_alias="U"), grants=(grant,), tree=tree)


def _in_scope(scope: UserScope, post_id, group_id) -> bool:
    """UserScope read the way filters/user_filter.home_in reads it"""
    if scope.posts is None and scope.groups is None:
        return True
    node = home_node(post_id, group_id)
    if node.kind == "post":
        return scope.posts is None or node.id in scope.posts
    if node.kind == "group":
        return scope.groups is None or node.id in scope.groups
    return False


@pytest.mark.parametrize("grant_key, home, covered", COVERS)
def test_covers_user_unit(grant_key, home, covered):
    auth = _context(grant_key)
    post_id, group_id = home
    target = User(id=6, username="t", username_alias="T", post_id=post_id, home_group_id=group_id)
    assert auth.covers_user(P.USER_VIEW, target) is covered
    assert auth.covers_home(P.USER_VIEW, post_id, group_id) is covered
    assert auth.covers_user(P.USER_UPDATE, target) is False          # another permission
    # the list form agrees with the check of one user
    assert _in_scope(auth.user_scope(P.USER_VIEW), post_id, group_id) is covered


@pytest.mark.parametrize("grant_key, archived_groups, home, covered", [
    ("g:2", (2,), (None, 2), False),       # a grant at an archived group covers nothing
    ("g:1", (2,), (None, 2), True),        # a user homed at an archived group stays covered from above
    ("root", (1, 2), (None, 2), True),
    ("g:1", (1,), (None, 2), False),
    ("g:2", (2,), (7, None), False),
    ("g:1", (2,), (7, None), True),
])
def test_covers_user_with_archived_groups(grant_key, archived_groups, home, covered):
    auth = _context(grant_key, archived_groups=archived_groups)
    assert auth.covers_home(P.USER_VIEW, *home) is covered
    assert _in_scope(auth.user_scope(P.USER_VIEW), *home) is covered


def test_home_node_is_the_one_definition():
    assert home_node(None, None) == ROOT
    assert home_node(7, None) == Node.post(7)
    assert home_node(None, 3) == Node.group(3)
    assert home_node(7, 3) == Node.post(7)             # bad data with both: the post wins
    assert home_scope(User(id=1, username="u", username_alias="U", home_group_id=3)) == Node.group(3)
    assert home_scope(User(id=1, username="u", username_alias="U", post_id=7)) == Node.post(7)
    assert home_scope(User(id=1, username="u", username_alias="U")) == ROOT


# ---------------------------------------------------------------- GET /users/{id}

async def test_user_view_at_the_corps_covers_its_staff(client, db, headers):
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    staff = await make_user(db, home_group_id=corps.id)
    caller = await make_node_administrator(db, Node.group(corps.id))
    r = await client.get(_user(staff.id), headers=headers(caller))
    assert r.status_code == 200, r.text
    assert r.json()["id"] == staff.id


async def test_a_grant_below_the_home_group_does_not_cover_it(client, db, headers):
    corps, brigade, _plain, (p1, *_) = await make_unit_tree(db)
    staff = await make_user(db, home_group_id=corps.id)
    for node in (Node.group(brigade.id), Node.post(p1.id)):
        caller = await make_node_administrator(db, node)
        r = await client.get(_user(staff.id), headers=headers(caller))
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "user_self_only"


async def test_archived_grant_group_covers_nothing(client, db, headers):
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    staff = await make_user(db, home_group_id=brigade.id)
    at_brigade = await make_node_administrator(db, Node.group(brigade.id))
    at_corps = await make_node_administrator(db, Node.group(corps.id))
    assert (await client.get(_user(staff.id), headers=headers(at_brigade))).status_code == 200
    brigade.is_deleted = True
    db.add(brigade)
    await db.commit()
    r = await client.get(_user(staff.id), headers=headers(at_brigade))
    assert r.status_code == 403, r.text
    # the user stays where it is and is managed from above
    assert (await client.get(_user(staff.id), headers=headers(at_corps))).status_code == 200


async def test_a_user_without_a_home_is_covered_at_the_root_only(client, db, headers):
    corps, _brigade, _plain, _posts = await make_unit_tree(db)
    homeless = await make_user(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    assert (await client.get(_user(homeless.id), headers=headers(caller))).status_code == 403
    assert (await client.get(_user(homeless.id), headers=headers(await make_node_administrator(db, ROOT)))).status_code == 200


# ---------------------------------------------------------------- lists, records, certificates, statistics

async def _homed(db):
    """The unit tree with one user at every home: C, B, S (groups), P1, P2, P0, P3, P4 (posts) and none"""
    corps, brigade, plain, (p1, p2, p0, p3, p4) = await make_unit_tree(db)
    users = {
        "C": await make_user(db, home_group_id=corps.id),
        "B": await make_user(db, home_group_id=brigade.id),
        "S": await make_user(db, home_group_id=plain.id),
        "P1": await make_user(db, post_id=p1.id),
        "P2": await make_user(db, post_id=p2.id),
        "P0": await make_user(db, post_id=p0.id),
        "P3": await make_user(db, post_id=p3.id),
        "P4": await make_user(db, post_id=p4.id),
        "none": await make_user(db),
    }
    return corps, brigade, plain, (p1, p2, p0, p3, p4), users


def _ids_of(users: dict, *names: str) -> list:
    return sorted(users[name].id for name in names)


async def _listed(client, h, **params) -> list:
    r = await client.get(USERS, params={"page_size": 100, **params}, headers=h)
    assert r.status_code == 200, r.text
    searched = await client.get(V1.path(SearchRoutes.USERS), params={"page_size": 100, **params}, headers=h)
    assert searched.status_code == 200, searched.text
    ids = sorted(u["id"] for u in r.json())
    assert sorted(u["id"] for u in searched.json()["items"]) == ids, "the search lists the same users"
    assert searched.json()["total"] == len(ids)
    return ids


async def test_corps_admin_lists_corps_staff_and_users_below(client, db, headers):
    corps, brigade, _plain, _posts, users = await _homed(db)
    at_corps = await make_node_administrator(db, Node.group(corps.id))
    assert await _listed(client, headers(at_corps)) == sorted(
        [*_ids_of(users, "C", "B", "P0", "P1", "P2"), at_corps.id])
    # a grant below the home of the corps staff: the staff of the corps are not listed (and never named)
    at_brigade = await make_node_administrator(db, Node.group(brigade.id))
    assert await _listed(client, headers(at_brigade)) == sorted([*_ids_of(users, "B", "P1", "P2"), at_brigade.id])
    # the root: everyone, users without a home included
    everyone = await _listed(client, headers(await make_admin(db)))
    assert set(_ids_of(users, *users)) <= set(everyone)


async def test_brigade_filter_finds_users_homed_at_the_brigade(client, db, headers):
    corps, brigade, plain, (p1, *_), users = await _homed(db)
    h = headers(await make_admin(db))
    assert await _listed(client, h, brigade_ids=[brigade.id], membership="home") == _ids_of(users, "B", "P1", "P2")
    assert await _listed(client, h, corps_ids=[corps.id], membership="home") == _ids_of(users, "C", "B", "P0", "P1", "P2")
    assert await _listed(client, h, group_ids=[plain.id], membership="home") == _ids_of(users, "S", "P3")
    assert await _listed(client, h, post_ids=[p1.id], membership="home") == _ids_of(users, "P1")
    # any (the default): the home side counts too
    assert set(_ids_of(users, "B", "P1", "P2")) <= set(await _listed(client, h, brigade_ids=[brigade.id]))
    # assigned only: a home is no assignment
    assert await _listed(client, h, brigade_ids=[brigade.id], membership="assigned") == []


async def test_archived_group_home_users_follow_user_archive(client, db, headers):
    corps, brigade, _plain, _posts, _users = await _homed(db)
    other = await make_group(db, name="Brigade B2", parent_id=corps.id, kind="brigade")
    gone_b = await make_user(db, home_group_id=brigade.id)
    gone_other = await make_user(db, home_group_id=other.id)
    for user in (gone_b, gone_other):
        user.is_deleted = True
        user.is_active = False
        db.add(user)
    await db.commit()
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.USER_VIEW]), Node.group(corps.id))
    await assign(db, caller, await make_role(db, [P.USER_ARCHIVE]), Node.group(other.id))
    h = headers(caller)
    listed = await _listed(client, h, include_deleted="true")
    assert gone_other.id in listed, "user.archive covers the home group of this archived user"
    assert gone_b.id not in listed, "user.view covers it, user.archive does not"
    assert gone_other.id not in await _listed(client, h)
    assert (await client.get(_user(gone_other.id), headers=h)).status_code == 200
    assert (await client.get(_user(gone_b.id), headers=h)).status_code == 404


async def test_user_record_names_the_home_group_and_its_units(client, db, headers):
    corps, brigade, plain, _posts, users = await _homed(db)
    h = headers(await make_admin(db))

    def ref(group):
        return {"id": group.id, "name": group.name}

    expected = {
        "C": {"home": {"kind": "group", "id": corps.id, "name": corps.name, "group_kind": "corps"},
              "post": None, "brigade": None, "corps": ref(corps)},
        "B": {"home": {"kind": "group", "id": brigade.id, "name": brigade.name, "group_kind": "brigade"},
              "post": None, "brigade": ref(brigade), "corps": ref(corps)},
        "S": {"home": {"kind": "group", "id": plain.id, "name": plain.name, "group_kind": "group"},
              "post": None, "brigade": None, "corps": None},
    }
    listed = {u["id"]: u for u in (await client.get(USERS, params={"page_size": 100}, headers=h)).json()}
    for name, units in expected.items():
        one = await client.get(_user(users[name].id), headers=h)
        assert one.status_code == 200, one.text
        assert {key: one.json()[key] for key in units} == units
        assert one.json()["post_id"] is None
        assert {key: listed[users[name].id][key] for key in units} == units
        me = await client.get(V1.path(AuthRoutes.ME), headers=headers(users[name]))
        assert me.status_code == 200, me.text
        assert {key: me.json()[key] for key in units} == units


async def test_certificates_of_corps_staff_follow_certificate_view_at_the_corps(client, db, headers):
    corps, brigade, _plain, _posts, users = await _homed(db)
    rows = {name: await make_certificate_row(db, users[name]) for name in ("C", "B", "P1", "P4", "none")}
    certificates = V1.path(CertificateRoutes.ROOT)

    async def listed(caller, **params) -> list:
        r = await client.get(certificates, params={"page_size": 100, **params}, headers=headers(caller))
        assert r.status_code == 200, r.text
        return sorted(item["id"] for item in r.json())

    def ids(*names: str) -> list:
        return sorted(rows[name].id for name in names)

    at_corps = await make_node_administrator(db, Node.group(corps.id))
    at_brigade = await make_node_administrator(db, Node.group(brigade.id))
    admin = await make_admin(db)
    assert await listed(at_corps) == ids("C", "B", "P1")
    assert await listed(at_brigade) == ids("B", "P1")
    assert await listed(admin) == ids("C", "B", "P1", "P4", "none")
    # the unit filters follow the home node: a user homed at the unit or below it
    assert await listed(admin, corps_ids=[corps.id]) == ids("C", "B", "P1")
    assert await listed(admin, brigade_ids=[brigade.id]) == ids("B", "P1")
    assert await listed(at_corps, brigade_ids=[brigade.id]) == ids("B", "P1")
    # the certificates of one user: certificate.view must cover the user
    of_staff = V1.path(UserRoutes.USER_CERTIFICATES, user_id=users["C"].id)
    assert (await client.get(of_staff, headers=headers(at_corps))).status_code == 200
    assert (await client.get(of_staff, headers=headers(at_brigade))).status_code == 403


async def test_statistics_count_group_homed_users_in_scope(client, db, headers):
    corps, brigade, _plain, _posts, users = await _homed(db)
    statistics = V1.path(StatisticsRoutes.ROOT)

    async def total(caller) -> int:
        r = await client.get(statistics, headers=headers(caller))
        assert r.status_code == 200, r.text
        return r.json()["users"]["total"]

    at_corps = await make_node_administrator(db, Node.group(corps.id))        # no home: not counted
    assert await total(at_corps) == len(_ids_of(users, "C", "B", "P0", "P1", "P2"))
    at_brigade = await make_node_administrator(db, Node.group(brigade.id), home_group_id=brigade.id)
    assert await total(at_brigade) == len(_ids_of(users, "B", "P1", "P2")) + 1
    everyone = await total(await make_admin(db))
    assert everyone == len(users) + 3           # the three callers too, the users without a home included


def test_home_in_is_the_sql_form_of_user_scope():
    def sql(scope: UserScope) -> str:
        clause = home_in(scope)
        return "" if clause is None else str(clause.compile(compile_kwargs={"literal_binds": True}))

    assert home_in(UserScope(posts=None, groups=None)) is None, "every user, users without a home included"
    assert sql(UserScope()) == "false"
    both = sql(UserScope(posts=frozenset({7, 9}), groups=frozenset({2})))
    assert "users.post_id IN (7, 9)" in both and "users.home_group_id IN (2)" in both and " OR " in both
    assert "users.post_id IS NULL" in both, "bad data with both homes: the post wins, as in home_node"
    assert "home_group_id" not in sql(UserScope(posts=frozenset({7}), groups=frozenset()))
    assert "IN (7" not in sql(UserScope(posts=frozenset(), groups=frozenset({2})))


# ---------------------------------------------------------------- create / update with home_group_id

def _create_form(username: str, user_type: str = "operator", **home: int) -> dict:
    return {"username": username, "username_alias": "Staff", "user_type": user_type,
            **{name: str(value) for name, value in home.items()}}


async def _assignments(db, user_id: int) -> list:
    rows = await db.exec(select(RoleAssignment.role_id, RoleAssignment.scope_key)
                         .where(col(RoleAssignment.user_id) == user_id).order_by(col(RoleAssignment.id)))
    return [tuple(row) for row in rows.all()]


async def test_create_user_homed_at_a_brigade_gets_its_base_role_there(client, db, headers):
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    r = await client.post(USERS, headers=headers(caller), data=_create_form("brigade_staff", home_group_id=brigade.id))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["home_group_id"], body["post_id"]) == (brigade.id, None)
    assert body["home"] == {"kind": "group", "id": brigade.id, "name": brigade.name, "group_kind": "brigade"}
    assert body["brigade"] == {"id": brigade.id, "name": brigade.name}
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    assert await _assignments(db, body["id"]) == [(operator.id, f"g:{brigade.id}")]
    # the audit row sits at the home group
    row = (await db.exec(select(AuditLog).where(col(AuditLog.resource_id) == body["id"],
                                                col(AuditLog.event) == AuditEvent.USER_CREATE.code))).one()
    assert (row.scope_key, row.scope_group_id, row.scope_post_id) == (f"g:{brigade.id}", brigade.id, None)
    # /auth/me of the new user names the same home
    created = (await db.exec(select(User).where(col(User.id) == body["id"]))).one()
    me = (await client.get(V1.path(AuthRoutes.ME), headers=headers(created))).json()
    assert (me["home_group_id"], me["post_id"], me["home"]["id"]) == (brigade.id, None, brigade.id)


async def test_create_at_a_group_needs_user_create_covering_it(client, db, headers):
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    at_brigade = await make_node_administrator(db, Node.group(brigade.id))
    # the corps is above the caller's grant: the same 403 for a live, an archived and an unknown group
    for group_id in (corps.id, 10**6):
        r = await client.post(USERS, headers=headers(at_brigade), data=_create_form("nope", home_group_id=group_id))
        assert r.status_code == 403, r.text
        assert (r.json()["code"], r.json()["action"]) == ("permission_required_for_action", "create_user")
    ok = await client.post(USERS, headers=headers(at_brigade), data=_create_form("own_staff", home_group_id=brigade.id))
    assert ok.status_code == 200, ok.text


async def test_create_with_a_certificate_at_a_group_checks_the_certificate_rights_there(client, db, headers):
    corps, _brigade, _plain, _posts = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    r = await client.post(
        USERS, headers=headers(caller), data=_create_form("corps_staff", home_group_id=corps.id),
        files={"certificate": ("cert.pem", make_certificate_bytes("cn-corps-staff"), "application/x-pem-file")})
    assert r.status_code == 200, r.text         # certificate.view / certificate.create at the corps, not at the root
    assert r.json()["home_group_id"] == corps.id


@pytest.mark.parametrize("method", ["post", "patch"])
async def test_both_homes_are_422(client, db, headers, method):
    corps, _brigade, _plain, (p1, *_) = await make_unit_tree(db)
    admin = await make_admin(db)
    target = await make_user(db)
    if method == "post":
        r = await client.post(USERS, headers=headers(admin),
                              data=_create_form("both", post_id=p1.id, home_group_id=corps.id))
    else:
        r = await client.patch(_user(target.id), headers=headers(admin),
                               data={"post_id": str(p1.id), "home_group_id": str(corps.id)})
    assert r.status_code == 422, r.text
    (error,) = r.json()["errors"]
    assert error["code"] == "home_node_conflict"
    assert "home_group_id" in (error.get("pointer") or error.get("parameter") or "")


async def test_an_archived_or_unknown_home_group_is_refused(client, db, headers):
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    admin = await make_admin(db)
    target = await make_user(db, home_group_id=brigade.id)
    brigade.is_deleted = True
    db.add(brigade)
    await db.commit()
    h = headers(admin)
    created = await client.post(USERS, headers=h, data=_create_form("late", home_group_id=brigade.id))
    assert created.status_code == 409, created.text
    assert (created.json()["code"], created.json()["group_id"]) == ("scope_group_archived", brigade.id)
    other = await make_user(db)
    moved = await client.patch(_user(other.id), headers=h, data={"home_group_id": str(brigade.id)})
    assert moved.status_code == 409 and moved.json()["code"] == "scope_group_archived", moved.text
    # the current home sent again is no move: accepted though the group is archived now
    same = await client.patch(_user(target.id), headers=h, data={"home_group_id": str(brigade.id),
                                                                 "username_alias": "Still here"})
    assert same.status_code == 200, same.text
    assert same.json()["home_group_id"] == brigade.id
    for response in (await client.post(USERS, headers=h, data=_create_form("nowhere", home_group_id=10**6)),
                     await client.patch(_user(other.id), headers=h, data={"home_group_id": str(10**6)})):
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "scope_group_not_found"
    await db.refresh(other)
    assert (other.post_id, other.home_group_id) == (None, None)


async def test_move_from_post_to_group_needs_user_update_at_both(client, db, headers, events_on):
    corps, brigade, _plain, (p1, *_) = await make_unit_tree(db)
    target = await make_user(db, post_id=p1.id, user_type=UserType.OPERATOR)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    await assign(db, target, operator, Node.post(p1.id))
    at_post = await make_node_administrator(db, Node.post(p1.id))
    refused = await client.patch(_user(target.id), headers=headers(at_post), data={"home_group_id": str(brigade.id)})
    assert refused.status_code == 403, refused.text
    assert (refused.json()["code"], refused.json()["action"]) == ("permission_required_for_action", "move_user")
    # the same 403 for an unknown group outside the caller's reach
    unknown = await client.patch(_user(target.id), headers=headers(at_post), data={"home_group_id": str(10**6)})
    assert unknown.status_code == 403 and unknown.json()["code"] == "permission_required_for_action", unknown.text

    at_corps = await make_node_administrator(db, Node.group(corps.id))
    moved = await client.patch(_user(target.id), headers=headers(at_corps), data={"home_group_id": str(brigade.id)})
    assert moved.status_code == 200, moved.text
    assert (moved.json()["post_id"], moved.json()["home_group_id"]) == (None, brigade.id)
    assert moved.json()["post"] is None and moved.json()["home"]["kind"] == "group"
    # the base role of the type follows the home (tests/users/test_base_roles_follow_home.py)
    assert await _assignments(db, target.id) == [(operator.id, f"g:{brigade.id}")]
    # one user.changed at the new home (the group and above) and one at the old home (the post)
    events = [(row.type, row.scope_key, row.user_id) for row in (await db.exec(
        select(OutboxEvent).order_by(col(OutboxEvent.id)))).all()]
    assert events == [("user.changed", f"cg:{brigade.id}", target.id), ("user.changed", f"p:{p1.id}", None)]

    # and back to a post: the home group is cleared
    back = await client.patch(_user(target.id), headers=headers(at_corps), data={"post_id": str(p1.id)})
    assert back.status_code == 200, back.text
    assert (back.json()["post_id"], back.json()["home_group_id"]) == (p1.id, None)
    # between groups: user.update must cover the new one too
    await client.patch(_user(target.id), headers=headers(at_corps), data={"home_group_id": str(brigade.id)})
    at_brigade = await make_node_administrator(db, Node.group(brigade.id))
    up = await client.patch(_user(target.id), headers=headers(at_brigade), data={"home_group_id": str(corps.id)})
    assert up.status_code == 403 and up.json()["action"] == "move_user", up.text
    up = await client.patch(_user(target.id), headers=headers(at_corps), data={"home_group_id": str(corps.id)})
    assert up.status_code == 200 and up.json()["home_group_id"] == corps.id, up.text
    # the brigade's administrator no longer sees the user
    assert (await client.get(_user(target.id), headers=headers(at_brigade))).status_code == 403


async def test_type_change_puts_the_new_base_role_at_the_home_group(client, db, headers):
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    created = await client.post(USERS, headers=headers(caller), data=_create_form("typed", home_group_id=brigade.id))
    assert created.status_code == 200, created.text
    user_id = created.json()["id"]
    changed = await client.patch(_user(user_id), headers=headers(caller), data={"user_type": "analyst"})
    assert changed.status_code == 200, changed.text
    analyst = await builtin_role(db, BuiltinRole.ANALYST)
    assert await _assignments(db, user_id) == [(analyst.id, f"g:{brigade.id}")]
    # the bar of a new user's default assignment is the home group: a caller below it cannot change the type
    below = await make_node_administrator(db, Node.group(brigade.id))
    staff = await make_user(db, home_group_id=corps.id)
    refused = await client.patch(_user(staff.id), headers=headers(below), data={"user_type": "analyst"})
    assert refused.status_code == 403, refused.text


async def test_changes_to_corps_staff_follow_the_home_group(client, db, headers):
    """check_target_user reads the home group: the corps administrator manages the staff, the brigade's does not"""
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    staff = await make_user(db, home_group_id=corps.id)
    at_corps = await make_node_administrator(db, Node.group(corps.id))
    at_brigade = await make_node_administrator(db, Node.group(brigade.id))
    for caller, status in ((at_brigade, 403), (at_corps, 200)):
        renamed = await client.patch(_user(staff.id), headers=headers(caller), data={"username_alias": "Renamed"})
        assert renamed.status_code == status, renamed.text
        archived = await client.post(V1.path(UserRoutes.USER_ARCHIVE, user_id=staff.id), headers=headers(caller))
        assert archived.status_code == status, archived.text
        restored = await client.post(V1.path(UserRoutes.USER_RESTORE, user_id=staff.id), headers=headers(caller))
        assert restored.status_code == status, restored.text
        sessions = await client.get(V1.path(UserRoutes.USER_SESSIONS, user_id=staff.id), headers=headers(caller))
        assert sessions.status_code == status, sessions.text


def test_the_unit_fields_of_a_user_record_are_declared_once():
    """UserUnits (the service), UserUnitFields (the mixin) and both user records name the same four members, last"""
    names = tuple(field.name for field in dataclasses.fields(UserUnits))
    assert names == tuple(UserUnitFields.model_fields) == ("home", "post", "brigade", "corps")
    for record in (UserResponse, UserInfoResponse):
        assert tuple(record.model_fields)[-len(names):] == names
        assert "home_group_id" in record.model_fields
    schemas = V1.openapi(fastapi_app)["components"]["schemas"]
    assert {"UserResponse", "UserInfoResponse"} <= set(schemas)
    assert not {"UserUnitFields", "UserRecordFields", "UserInfoFields"} & set(schemas)


# ---------------------------------------------------------------- holders below a group home (audit M5)

async def test_audit_rows_of_corps_staff_are_read_at_the_corps_not_below(client, db, headers):
    """audit.view_scope reads the rows of the groups where it is held or that lie below such a group: the rows of a
    user homed at the corps sit at the corps and are not shown to a holder at its brigade or post"""
    corps, brigade, _plain, (p1, *_) = await make_unit_tree(db)
    staff = await make_user(db, home_group_id=corps.id)
    admin = await make_admin(db)
    renamed = await client.patch(_user(staff.id), headers=headers(admin), data={"username_alias": "Chief"})
    assert renamed.status_code == 200, renamed.text
    row = (await db.exec(select(AuditLog).where(col(AuditLog.resource_id) == staff.id,
                                                col(AuditLog.event) == AuditEvent.USER_UPDATE.code))).one()
    assert row.scope_key == f"g:{corps.id}"
    entries = V1.path(AuditRoutes.ROOT)
    for node, seen in ((Node.group(corps.id), True), (Node.group(brigade.id), False), (Node.post(p1.id), False)):
        reader = await make_node_administrator(db, node)       # audit.view_scope there, not audit.view
        listed = await client.get(entries, params={"page_size": 200}, headers=headers(reader))
        assert listed.status_code == 200, listed.text
        assert (row.id in {entry["id"] for entry in listed.json()}) is seen, node.key
        one = await client.get(V1.path(AuditRoutes.ENTRY_BY_ID, audit_id=row.id), headers=headers(reader))
        assert one.status_code == (200 if seen else 403), one.text
        assert seen or one.json()["code"] == "audit_entry_access_denied"


async def test_certificates_and_sessions_of_corps_staff_are_refused_below_the_corps(client, db, headers):
    """A holder of every tree permission at the brigade does not cover the staff of the corps: upload, revoke and
    ending sessions answer as for any user outside their rights; the holder at the corps does all three"""
    corps, brigade, _plain, _posts = await make_unit_tree(db)
    staff = await make_user(db, home_group_id=corps.id)
    certificate = await make_certificate_row(db, staff)
    at_brigade = await make_node_administrator(db, Node.group(brigade.id))
    at_corps = await make_node_administrator(db, Node.group(corps.id))
    upload = V1.path(UserRoutes.USER_CERTIFICATE_UPLOAD, user_id=staff.id)
    revoke = V1.path(UserRoutes.USER_CERTIFICATE_REVOKE, user_id=staff.id, certificate_id=certificate.id)
    listed = V1.path(UserRoutes.USER_CERTIFICATES, user_id=staff.id)
    end_all = V1.path(UserRoutes.USER_SESSIONS_END, user_id=staff.id)
    end_one = V1.path(UserRoutes.USER_SESSION_END, user_id=staff.id, session_id=10**6)

    def file(name: str) -> dict:
        return {"file": ("cert.pem", make_certificate_bytes(name), "application/x-pem-file")}

    h = headers(at_brigade)
    refused = [
        await client.get(listed, headers=h),
        await client.post(upload, headers=h, files=file("cn-refused"), data={"label": "Laptop"}),
        await client.post(revoke, headers=h, json={"reason": "key_compromise"}),
        await client.post(end_all, headers=h),
        await client.post(end_one, headers=h),
    ]
    for response in refused:
        assert response.status_code == 403, (response.request.url, response.text)
    await db.refresh(certificate)
    assert certificate.revoked_at is None
    assert (await db.exec(select(UserCertificate).where(col(UserCertificate.user_id) == staff.id))).all() == [certificate]

    h = headers(at_corps)
    assert (await client.get(listed, headers=h)).status_code == 200
    uploaded = await client.post(upload, headers=h, files=file("cn-accepted"), data={"label": "Laptop"})
    assert uploaded.status_code in (200, 201), uploaded.text
    revoked = await client.post(revoke, headers=h, json={"reason": "key_compromise"})
    assert revoked.status_code == 200, revoked.text
    assert (await client.post(end_all, headers=h)).status_code == 200
    assert (await client.post(end_one, headers=h)).status_code == 404      # covered: the unknown session is told


async def test_assigned_membership_of_a_user_homed_at_a_group(client, db, headers):
    """membership=assigned finds a group-homed user by an assignment below the home, only for callers who cover the
    user by the home and only at nodes the caller may name (the rule of as_seen_by)"""
    corps, brigade, plain, (p1, _p2, _p0, p3, _p4) = await make_unit_tree(db)
    staff = await make_user(db, home_group_id=corps.id, user_type=UserType.OPERATOR)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    await assign(db, staff, operator, Node.post(p1.id))        # inside the brigade, below the home
    await assign(db, staff, operator, Node.post(p3.id))        # in the sector, outside the corps

    # the holder at the corps covers the user: the home is the corps, the assignment is in the brigade
    at_corps = headers(await make_node_administrator(db, Node.group(corps.id)))
    for filters in ({"post_ids": [p1.id]}, {"brigade_ids": [brigade.id]}, {"group_ids": [brigade.id]}):
        assert staff.id in await _listed(client, at_corps, membership="assigned", **filters), filters
        assert staff.id in await _listed(client, at_corps, **filters), filters                    # any
        assert staff.id not in await _listed(client, at_corps, membership="home", **filters), filters
    assert staff.id in await _listed(client, at_corps, corps_ids=[corps.id], membership="home")
    assert staff.id in await _listed(client, at_corps, corps_ids=[corps.id], membership="assigned")

    # the holder at the brigade sees the assignment's node but does not cover the user: never listed
    at_brigade = headers(await make_node_administrator(db, Node.group(brigade.id)))
    for membership in ("assigned", "any", "home"):
        assert staff.id not in await _listed(client, at_brigade, brigade_ids=[brigade.id], membership=membership)
        assert staff.id not in await _listed(client, at_brigade, post_ids=[p1.id], membership=membership)

    # a caller who covers the user (user.view at the root) but may name posts only inside the corps (post.view
    # there): the assignment at the sector's post is not located, the one at the brigade's post is
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.USER_VIEW]), ROOT)
    await assign(db, caller, await make_role(db, [P.POST_VIEW]), Node.group(corps.id))
    h = headers(caller)
    assert staff.id in await _listed(client, h, post_ids=[p1.id], membership="assigned")
    assert staff.id not in await _listed(client, h, post_ids=[p3.id], membership="assigned")
    assert staff.id not in await _listed(client, h, group_ids=[plain.id], membership="home")
