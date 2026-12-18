"""The locks of a write that changes a user's assignments through the home or the type (the type change route and the
home move of PATCH /users/{id}, and the base role repair tool, auth/roles/base_role_repair.py), in the one order every
writer takes them. A missing user raises ApiError(USER_NOT_FOUND) (the route answers it; the repair tool turns it into a skip).

The order: the administrators' lock (auth/roles/integrity.lock_administrators), the node that is or becomes the user's
home, the user row (its id only), the user's assignments and their roles (shared), then the user entity."""
from typing import Iterable, Optional

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.roles.integrity import lock_administrators
from app.backend.auth.tree.scope import Node
from app.backend.enums.errors import ErrorCode
from app.backend.errors.problems import ApiError
from app.backend.models.post import Post
from app.backend.models.role import Role
from app.backend.models.role_assignment import RoleAssignment
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.system_role_assignment import SystemRoleAssignment
from app.backend.models.user import User
from app.backend.utils.row_locks import lock as lock_row
from app.backend.utils.row_locks import lock_all, lock_first

__all__ = ["lock_home_node", "lock_node", "lock_user_and_roles"]


async def lock_node(session: AsyncSession, node: Node, first: bool = False) -> None:
    """A post or group row locked shared by id with plain columns, never the Post entity (its presence subqueries
    are a plain read); nothing for the root. Before the user, whose entity lock takes the snapshot on MariaDB: a
    write whose foreign key names the node (users.post_id / home_group_id, role_assignments.scope_post_id /
    scope_group_id) checks it against that row with a locking read, so a concurrent move, archive or edit of the
    node must be seen whole, before or after, never a 1020. Shared: writes that name one node run side by side, and
    a move or archive of a post or a unit takes the row FOR UPDATE and never the administrators' lock, a user or a
    role row, so the order administrators, (role,) node, user meets no cycle. The id comes from the client and may
    not exist, as the role id of users.py _lock_role_then_user: the stated exception to "never lock a row that may not
    exist"."""
    take = lock_first if first else lock_row
    if node.kind == "post":
        await take(session, select(Post.id, Post.is_deleted).where(col(Post.id) == node.id), shared=True)
    elif node.kind == "group":
        await take(session, select(ScopeGroup.id, ScopeGroup.is_deleted).where(col(ScopeGroup.id) == node.id),
                   shared=True)


async def lock_home_node(session: AsyncSession, post_id: Optional[int], home_group_id: Optional[int],
                         first: bool = False) -> None:
    """The post or group a request names as the home of a user, locked shared (lock_node): after the
    administrators' lock and before the user in an update, as the first statement of the write (first) in a create.
    A concurrent archive of the node is seen whole, before or after (409 post_archived / scope_group_archived, or
    the home set first). Locked whether or not the request turns out to be a move (unknown before the user is read).
    A user's home move is no tree move: it takes no move locks and a node with a waiting move is not busy for it."""
    if post_id is not None:
        await lock_node(session, Node.post(post_id), first)
    elif home_group_id is not None:
        await lock_node(session, Node.group(home_group_id), first)


async def lock_user_and_roles(session: AsyncSession, user_id: int, post_id: Optional[int] = None,
                              home_group_id: Optional[int] = None, also_roles: Iterable[int] = ()) -> User:
    """The locks of a type change and of a home move (both change assignments: the base role follows the home), in
    one order, before any plain read: the administrators' lock, the node that
    becomes the user's home (post_id or home_group_id of the request, lock_home_node), the user row (its id
    only), the user's assignments and their roles (shared), then the user entity. Locking the User entity reads the
    presence subqueries, a plain read that takes the snapshot on MariaDB: a permission added to one of the roles
    meanwhile (the role edit locks the role row first and reads the types of its holders) is seen whole, before or
    after, and one of the two answers 409, never both succeed. The assignments of the user stay as read: every
    writer of them locks the user first. An archived user takes no role locks (the route answers 404). also_roles:
    role ids locked with them, archived user or not (the repair tool names the base role the user may not hold yet)."""
    await lock_administrators(session)
    await lock_home_node(session, post_id, home_group_id)
    found = await lock_row(session, select(User.id, User.is_deleted).where(col(User.id) == user_id))
    role_ids = set(also_roles)
    if found is not None and not found[1]:
        role_ids |= {
            *await lock_all(session, select(RoleAssignment.role_id).where(col(RoleAssignment.user_id) == user_id), shared=True),
            *await lock_all(session, select(SystemRoleAssignment.role_id).where(col(SystemRoleAssignment.user_id) == user_id),
                            shared=True),
        }
    if role_ids:
        await lock_all(session, select(Role.id).where(col(Role.id).in_(sorted(role_ids))).order_by(col(Role.id)), shared=True)
    user = await lock_row(session, select(User).where(col(User.id) == user_id))
    if not user:
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    return user
