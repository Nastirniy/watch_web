"""Helpers of the user tests: the unit tree of the home node tests and administrators of one node"""
from typing import List, Tuple

from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.scope import Node
from app.backend.enums.general import BuiltinRole, UserType
from app.backend.models.post import Post
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.user import User
from tests.helpers import assign, builtin_role, make_group, make_post, make_user


async def make_unit_tree(db: AsyncSession) -> Tuple[ScopeGroup, ScopeGroup, ScopeGroup, List[Post]]:
    """corps C > brigade B > posts P1, P2; corps C > post P0; plain group S > post P3; post P4 at the root.
    Returns (C, B, S, [P1, P2, P0, P3, P4])."""
    corps = await make_group(db, name="Corps C", kind="corps")
    brigade = await make_group(db, name="Brigade B", parent_id=corps.id, kind="brigade")
    plain = await make_group(db, name="Sector S")
    posts = [
        await make_post(db, group_id=brigade.id),
        await make_post(db, group_id=brigade.id),
        await make_post(db, group_id=corps.id),
        await make_post(db, group_id=plain.id),
        await make_post(db),
    ]
    return corps, brigade, plain, posts


async def make_node_administrator(db: AsyncSession, node: Node, **home: int) -> User:
    """A user of type administrator holding the built-in administrator role (every tree permission) at the node;
    home: post_id or home_group_id of the user (none: no home)"""
    user = await make_user(db, user_type=UserType.ADMINISTRATOR, **home)
    await assign(db, user, await builtin_role(db, BuiltinRole.ADMINISTRATOR), node)
    return user
