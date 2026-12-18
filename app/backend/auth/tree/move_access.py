"""What a move of a post or a group needs, without the web framework: the routes answer from it (auth/roles/privileges.py,
check_covers), and a queued move runs through it without a request (services/moves/pending.py).

move_requirements: the permissions a move needs and where (spec of authorization v3: X.view AND X.update at both ends,
and post.view and post.update for what a group takes along). A post needs them covering its old and its new location,
a group or a brigade covering its old and its new parent; a grant on the node itself covers neither.

ungrantable_by_move: the H1 rule (auth/roles/privileges.py, "the scope tree is access too"): what the destination puts in
effect at the moved subtree that the caller could not grant there. The checks read the scope tree again inside the
write, after the locks of the move.

check_could_move: both, in that order: whether the caller could make the move now. The one decision of a queued move's
run (for the user who asked) and of a cancel by anyone else (POST /moves/{id}/cancel): who could not make the move
cannot cancel it either. The move routes ask the same two, with the existence of the target between them.
"""
from dataclasses import replace
from typing import Dict, FrozenSet, Iterable, List, Set, Tuple

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.context import AuthContext, load_scope_tree
from app.backend.auth.roles.integrity import switchable_permissions
from app.backend.auth.tree.scope import Node, ScopeTree
from app.backend.enums.errors import AccessErrorCode, RequiredPermissions
from app.backend.enums.general import MoveNodeKind, Permissions, RoleKind
from app.backend.errors.coded import CodedError
from app.backend.models.role import Permission, Role, RolePermission
from app.backend.models.role_assignment import RoleAssignment
from app.backend.models.user import User
from app.backend.utils.columns import not_archived


def move_requirements(kind: MoveNodeKind, old: Node, new: Node) -> Tuple[Tuple[Permissions, Node], ...]:
    """(permission, node it must cover) of a move, in the order the routes ask"""
    if MoveNodeKind(kind) is MoveNodeKind.POST:
        return tuple((permission, location) for location in (old, new)
                     for permission in (Permissions.POST_UPDATE, Permissions.POST_VIEW))
    return (
        (Permissions.SCOPE_GROUP_VIEW, new), (Permissions.SCOPE_GROUP_VIEW, old),
        *((Permissions.SCOPE_GROUP_UPDATE, location) for location in (old, new)),
        *((permission, location) for location in (old, new)
          for permission in (Permissions.POST_UPDATE, Permissions.POST_VIEW)),
    )


def view_requirements(kind: MoveNodeKind) -> Tuple[Permissions, ...]:
    """What a move needs, read at the node itself: who may follow a move (GET /moves/{id}) holds these there"""
    if MoveNodeKind(kind) is MoveNodeKind.POST:
        return (Permissions.POST_VIEW, Permissions.POST_UPDATE)
    return (Permissions.SCOPE_GROUP_VIEW, Permissions.SCOPE_GROUP_UPDATE, Permissions.POST_VIEW, Permissions.POST_UPDATE)


def not_covered(auth: AuthContext, permissions: Iterable[str], node: Node) -> Set[str]:
    return {name for name in set(permissions) if not auth.covers(name, node)}


async def _assignments_at(session: AsyncSession, nodes: Iterable[Node]) -> List[Tuple[int, str, FrozenSet[str]]]:
    """(user id, scope key, permissions) of every tree assignment at the nodes of a tree role that is not archived,
    held by a user who is not archived; the permissions are what some type could put in effect
    (switchable_permissions). System assignments act at the root, which a move never adds."""
    keys = sorted({node.key for node in nodes})
    if not keys:
        return []
    rows = (await session.exec(
        select(RoleAssignment.id, RoleAssignment.user_id, RoleAssignment.scope_key, Permission.name)
        .join(Role, col(Role.id) == col(RoleAssignment.role_id))
        .join(User, col(User.id) == col(RoleAssignment.user_id))
        .outerjoin(RolePermission, col(RolePermission.role_id) == col(Role.id))
        .outerjoin(Permission, col(Permission.id) == col(RolePermission.permission_id))
        .where(col(RoleAssignment.scope_key).in_(keys), not_archived(Role),
               col(Role.kind) == RoleKind.TREE.value, not_archived(User))
    )).all()
    heads: Dict[int, Tuple[int, str]] = {}
    names: Dict[int, Set[str]] = {}
    for assignment_id, user_id, scope_key, name in rows:
        heads[assignment_id] = (user_id, scope_key)
        held = names.setdefault(assignment_id, set())
        if name:
            held.add(name)
    return [(*heads[assignment_id], switchable_permissions(RoleKind.TREE, names[assignment_id]))
            for assignment_id in sorted(heads)]


async def newly_given(session: AsyncSession, added: Iterable[Node], already: Iterable[Node]) -> FrozenSet[str]:
    """Every permission the assignments at the added nodes give their user that the user does not hold already
    through an assignment at the already nodes (where the target node gets its grants from now)"""
    added_keys = {node.key for node in added}
    if not added_keys:
        return frozenset()
    held: Dict[int, Set[str]] = {}
    new: List[Tuple[int, FrozenSet[str]]] = []
    for user_id, scope_key, permissions in await _assignments_at(session, [*added, *already]):
        if scope_key in added_keys:
            new.append((user_id, permissions))
        else:
            held.setdefault(user_id, set()).update(permissions)
    return frozenset().union(*(permissions - held.get(user_id, set()) for user_id, permissions in new))


async def committed(session: AsyncSession, auth: AuthContext) -> AuthContext:
    """The caller with the scope tree read inside the write (after the route's locks)"""
    return replace(auth, tree=await load_scope_tree(session))


def live_nodes(tree: ScopeTree, nodes: Iterable[Node]) -> List[Node]:
    return [node for node in nodes if not tree.is_archived(node)]


async def ungrantable_by_move(session: AsyncSession, auth: AuthContext, moved: Node, new_parent: Node) -> List[str]:
    """A move of the post or group moved under new_parent (a group, the root): every assignment at the new parent's
    ancestors (itself included) that is not already above the moved node, nor inside it, nor at an archived node,
    applies at the moved subtree after the move. The permissions the caller could not grant at the moved node, as it
    stands before the move, of what each of them newly gives its user there (newly_given: less what the user already
    holds at the moved node), sorted."""
    current = await committed(session, auth)
    tree = current.tree
    above = set(tree.ancestors(moved)[1:])
    added = [node for node in live_nodes(tree, tree.ancestors(new_parent))
             if node not in above and not tree.contains(moved, node)]
    given = await newly_given(session, added, live_nodes(tree, tree.ancestors(moved)))
    return sorted(not_covered(current, given, moved))


async def check_could_move(session: AsyncSession, auth: AuthContext, kind: MoveNodeKind, old: Node, new: Node,
                           moved: Node, action: str) -> None:
    """The caller could make the move of moved (a post or a group of this kind) from old to new now: every permission
    of move_requirements covering its node (CodedError permission_required_for_action naming the first one lacking,
    with action), then the H1 rule (CodedError grant_exceeds_own_permissions listing what is lacking)."""
    for permission, node in move_requirements(kind, old, new):
        if not auth.covers(permission, node):
            name = permission.value
            raise CodedError(AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION,
                             required=RequiredPermissions(all=[name]).model_dump(), missing=[name],
                             permission=name, action=action)
    missing = await ungrantable_by_move(session, auth, moved, new)
    if missing:
        raise CodedError(AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, missing=missing)
