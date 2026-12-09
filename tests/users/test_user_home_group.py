"""A user's home node may be a scope group (users.home_group_id): one definition of "covers a user" for a home post,
a home group and no home, in AuthContext and in every route that reads it."""
import pytest

from app.backend.api.v1 import V1
from app.backend.auth.context import AuthContext, UserScope
from app.backend.auth.scope import ROOT, Grant, Node, ScopeTree, home_node
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import AuthRoutes, CertificateRoutes, SearchRoutes, StatisticsRoutes, UserRoutes
from app.backend.filters.user_filter import home_in
from app.backend.models.user import User
from app.backend.services.audit import home_scope
from tests.helpers import assign, make_admin, make_certificate_row, make_group, make_role, make_user
from tests.users.helpers import make_node_administrator, make_unit_tree

USERS = V1.path(UserRoutes.ROOT)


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
