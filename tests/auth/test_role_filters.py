"""Filters of the role lists (GET /roles and GET /search/roles): permissions (roles holding any of them; a
column-value filter, it only narrows and never answers 403). The id filter stays an exact single, as on every list."""
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import ROOT
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import RoleRoutes, SearchRoutes
from app.backend.models.role import Role
from tests.helpers import assign, make_admin, make_role, make_user

ROLES = V1.path(RoleRoutes.ROOT)
SEARCH_ROLES = V1.path(SearchRoutes.ROLES)
PATHS = [pytest.param(ROLES, id="list"), pytest.param(SEARCH_ROLES, id="search")]


async def _ids(client, path, h, **params) -> set:
    response = await client.get(path, params={"page_size": 200, "is_builtin": False, **params}, headers=h)
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["items"] if isinstance(body, dict) else body
    if isinstance(body, dict):
        assert body["total"] == len(items)
    return {item["id"] for item in items}


@pytest.mark.parametrize("path", PATHS)
async def test_permissions_any_of(client, db, headers, path):
    h = headers(await make_admin(db))
    posts = await make_role(db, [P.POST_VIEW])
    users = await make_role(db, [P.USER_VIEW, P.USER_UPDATE])
    both = await make_role(db, [P.POST_VIEW, P.USER_VIEW])
    other = await make_role(db, [P.TAG_VIEW])
    empty = await make_role(db, [])
    assert await _ids(client, path, h, permissions=[P.POST_VIEW.value]) == {posts.id, both.id}
    assert await _ids(client, path, h, permissions=[P.USER_VIEW.value]) == {users.id, both.id}
    assert await _ids(client, path, h, permissions=[P.POST_VIEW.value, P.USER_UPDATE.value]) == {
        posts.id, users.id, both.id}
    assert await _ids(client, path, h, permissions=[P.MEDIA_FORMAT_VIEW.value]) == set()
    listed = await _ids(client, path, h)
    assert {posts.id, users.id, both.id, other.id, empty.id} <= listed


@pytest.mark.parametrize("path", PATHS)
async def test_permissions_match_system_roles_and_builtin_ones(client, db, headers, path):
    h = headers(await make_admin(db))
    auditors = await make_role(db, [P.AUDIT_VIEW])
    assert await _ids(client, path, h, permissions=[P.AUDIT_VIEW.value]) == {auditors.id}
    response = await client.get(path, params={"page_size": 200, "is_builtin": True,
                                              "permissions": [P.AUDIT_VIEW.value]}, headers=h)
    items = response.json()["items"] if path == SEARCH_ROLES else response.json()
    builtin = (await db.exec(select(Role.id).where(col(Role.builtin_key) == "system_administrator"))).one()
    assert builtin in {item["id"] for item in items}


@pytest.mark.parametrize("path", PATHS)
async def test_permissions_only_narrow(client, db, headers, path):
    """A caller holding role.view without the permission it filters by: no 403, the same roles as any caller"""
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.ROLE_VIEW]), ROOT)
    h = headers(caller)
    holder = await make_role(db, [P.CERTIFICATE_EXPORT])
    assert await _ids(client, path, h, permissions=[P.CERTIFICATE_EXPORT.value]) == {holder.id}


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("params,error", [({"permissions": ["post.view", "no.such"]}, ("enum", "permissions.1")),
                                          ({"permission": "post.view"}, ("extra_forbidden", "permission"))])
async def test_unknown_permission_and_single_refused(client, db, headers, path, params, error):
    """An unknown permission name is no value of the enum; there is no single permission filter"""
    h = headers(await make_admin(db))
    response = await client.get(path, params=params, headers=h)
    assert response.status_code == 422, response.text
    assert [(item["code"], item["parameter"]) for item in response.json()["errors"]] == [error]
