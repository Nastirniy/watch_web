"""What audit params and scopes of a user, a role or a node are made of: names as they are at write time, the home
node of a user. No FastAPI (auth/ and the CLI use it too)."""
from typing import Tuple

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.tree.scope import Node, home_node
from app.backend.models.post import Post
from app.backend.models.role import Role
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.user import User

ROOT_NAME = "root"


__all__ = ["ROOT_NAME", "home_node", "home_scope", "node_name", "role_name", "user_facts"]


def home_scope(user: User) -> Node:
    """The scope of the audit rows about a user (user, session and certificate events) and the place of their
    events: their home node now (auth/tree/scope.home_node: the home post, the home group, the root without a home)"""
    return home_node(user.post_id, user.home_group_id)


async def user_facts(session: AsyncSession, user_id: int) -> Tuple[str, Node]:
    """(username, home node) of a user by id, plain columns only (never the User entity: its presence column
    properties read user_sessions, see auth/session/sessions.py)"""
    username, post_id, home_group_id = (await session.exec(
        select(User.username, User.post_id, User.home_group_id).where(col(User.id) == user_id))).one()
    return username, home_node(post_id, home_group_id)


async def role_name(session: AsyncSession, role_id: int) -> str:
    """From the identity map when the write loaded the role (assignments do), else one query. The role of an
    assignment exists (a foreign key; a role is deleted only with its assignments)."""
    role = await session.get(Role, role_id)
    if role is None:
        raise LookupError(f"role {role_id} not found")
    return role.name


async def node_name(session: AsyncSession, node: Node) -> str:
    """The name of a post or group as it is now, "root" for the root"""
    if node.kind == "post":
        return (await session.exec(select(Post.name).where(col(Post.id) == node.id))).one()
    if node.kind == "group":
        return (await session.exec(select(ScopeGroup.name).where(col(ScopeGroup.id) == node.id))).one()
    return ROOT_NAME
