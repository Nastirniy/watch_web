"""A user's home node may be a scope group (users.home_group_id): one definition of "covers a user" for a home post,
a home group and no home, in AuthContext and in every route that reads it."""
import pytest

from app.backend.api.v1 import V1
from app.backend.auth.context import AuthContext, UserScope
from app.backend.auth.scope import ROOT, Grant, Node, ScopeTree, home_node
from app.backend.enums.general import Permissions as P
from app.backend.enums.routes import UserRoutes
from app.backend.models.user import User
from app.backend.services.audit import home_scope
from tests.helpers import make_user
from tests.users.helpers import make_node_administrator, make_unit_tree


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
