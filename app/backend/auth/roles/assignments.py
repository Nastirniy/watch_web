"""Role assignments through the API (spec section 6: rules 1, 2, 4, 5, 6 and 7).

create_assignment and delete_assignment check who may add or remove an assignment and change the row in the session;
the route flushes and commits (the unique index uq_role_assignments_user_role_scope answers assignment_exists when
two requests pass the duplicate check together) and writes the audit row. The order tells an outsider nothing about
ids: the target user and the caller's scope answer before the existence or the state of a role, a group or a post.

    create: check_target_user(user.view 403 user_self_only, user.update) 403 -> archived user 404
            -> role unknown or archived 404
            -> check_assign_at(user.update and the role's permissions, the node) 403 (an unknown or archived node
               outside the caller's scope is not covered: the same 403 as a live one, a role without permissions
               included) -> the node exists and is live 404
            -> (a system role 409 role_is_system, right after the role) -> the boundary of the user's type 409
            -> the same role at the same node 409
    delete: check_target_user(user.view 403 user_self_only, user.update) 403 -> archived user 404
            -> the assignment of that user 404
            -> check_assign_at(user.update and its role's permissions, its node) 403
            -> the user's last assignment 409 (of a live role: another one of a live role remains; an assignment of
               an archived role grants nothing)
            -> the built-in administrator at the root: not taken from oneself while the administrator, and an
               administrator (system_administrator and administrator at the root) remains 409

change_user_type (PATCH /users/{user_id} with user_type, rule 4; the route ran rule 2, check_target_user with
user.update, first) gives the user the base roles of the new type (auth/roles/user_types.py): every assignment of the old
type's tree base role gets the new type's tree base role at the same node (at the root when the new one is at_root;
an assignment the user already has is kept and the replaced row merged into it), the system base roles of the old
type the new one lacks are removed and those it adds are given; then every assignment of both tables is checked
against the boundary of the new type:

            check_boundary_change(what the new boundary puts in effect of every existing assignment, both tables,
               archived roles included, that the old one left out: covered by the caller at its node) 403
               grant_exceeds_own_permissions
            -> check_assign_at(user.update and the new tree base role's permissions, at the node of the default
               assignment of a new user (the home node; the root without one or for an at_root base role), also when
               nothing is replaced, and at each target node; each added system base role at the root) 403
            -> the replacements written (the unique index answers a concurrent assignment of the new base role at
               the same node: the route maps it to 409 assignment_exists)
            -> every assignment of both tables, those of archived roles included, within the new boundary 409
               user_type_ceiling_exceeded
            (the route then ends the user's sessions, runs check_admin_kept and writes the audit row, one transaction)

move_base_role (PATCH /users/{user_id} with post_id or home_group_id that changes the home; owner, 2026-12-10): the
base role of a type sits at the home node, so it follows the home. plan_base_role_move reads and checks, before the
route looks at the new node (scope before existence, as create), move_base_role writes:

            the assignment of the type's tree base role at the old home node (auth/tree/scope.home_node: the root for a
               user without a home); none there, or an at_root base role (it sits at the root whatever the home):
               nothing moves. Every other assignment stays: another role at the old home, the base role at another
               node (given by hand, or left by a move made before this rule: the rows do not tell them apart;
               integrity.base_roles_away_from_home lists such users), the system base roles (no node)
            -> check_assign_at(user.update and what the assignment could put in effect, the old home) 403: the rule
               of delete (for another user check_target_user asked for it already)
            -> check_assign_at(user.update and the role's permissions, the new home) 403
               grant_exceeds_own_permissions: the rule of create. The whole request is refused: a user moved without
               the base role would keep rights at a unit they left and have none where they are
            -> the row removed and a new one written at the new home (created_by: the caller); the base role held
               there already: the row is only removed (merged_into), the role is held once
            (the route writes role_assignment.delete at the old node and role_assignment.create at the new one, and
            moved_assignments in the user.update row, in the transaction of the move)

With user_type in the same request the result and the checks are those of two requests, the type change and then
the move: the plan reads the NEW type (new_type). Its base role is the one given at the new home (the grant check),
the assignment that moves is the one change_user_type leaves at the old home (the old type's base role there, which
it replaces at the same node, or the new one already held there; the removal check reads the row as it stands), and
the route runs change_user_type first, move_base_role after it. A new type with an at_root base role moves nothing
(change_user_type takes the old base role to the root). A change away from an at_root type (system_administrator)
keeps its base role where the type change leaves it, at the root: only a user who had no home (old home: the root)
takes it to the new home. No effective administrator is touched by a move alone: the only assignment taken from the
root is a base role that is not at_root, and every type of an effective administrator has an at_root one
(tests/users/test_base_roles_follow_home.py keeps that; the route still runs check_admin_kept after a move away from
the root, and a type change runs it anyway).

create_assignment and change_user_type lock the target's users row first (SELECT ... FOR UPDATE, _lock_user), the
role edits the roles row (get_role_or_404(lock=True)): concurrent changes of one user, or of one role, run one after
another. The type change route locks the user's roles (shared) before it (auth/roles/locks.py lock_user_and_roles), so
a permission added to one of them and the new type are checked against each other, never both accepted.

check_role_permissions_added (PATCH /roles/{role_id}, PUT /roles/{role_id}/permissions/{permission_id}): permissions
added to a role reach every holder at once (both kinds of assignment), so every holder's type must allow them for the
role's kind (409 role_holders_exceed_user_type). Archived users are holders too: a restore gives them the role back as
it is. A permission of another level never reaches this: the route refuses it first (permission_level_mismatch).

assignment_views reads the assignments of a user with the role and the scope named, as dataclasses (the route
converts them into its response model). Every answer about another user's assignments goes through as_seen_by: an
assignment at a node the caller cannot see (AccessControlService.node_visible) keeps its id, role and time, its node
is hidden (scope None, node_visible False). The caller's own are always in full. The writes tell no more: create
answers through as_seen_by, delete answers nothing, their refusals carry permission names and the ids the caller
sent, and the items of user_type_ceiling_exceeded follow the same rule.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Set, Tuple

from loguru import logger
from sqlalchemy import delete as sa_delete
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.roles.privileges import (
    check_admin_kept,
    check_assign_at,
    check_boundary_change,
    check_target_user,
    every_assignment,
    holds_admin_at_root,
    removable_permissions,
    role_permission_names,
)
from app.backend.auth.roles.user_types import USER_TYPES, excess_permissions
from app.backend.auth.tree.scope import ROOT, Grant, Node, NodeKind, home_node
from app.backend.config import settings
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import BuiltinRole, Permissions, RoleKind, UserType
from app.backend.errors.problems import ApiError
from app.backend.models.post import Post
from app.backend.models.role import Permission, Role, RolePermission
from app.backend.models.role_assignment import RoleAssignment, scope_columns
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.system_role_assignment import SystemRoleAssignment
from app.backend.models.user import User
from app.backend.utils.columns import not_archived, union_rows
from app.backend.utils.row_locks import lock


@dataclass(frozen=True)
class AssignmentRoleView:
    id: int
    name: str
    display_name: str
    is_builtin: bool
    is_deleted: bool    # an archived role grants nothing until it is restored


@dataclass(frozen=True)
class AssignmentScopeView:
    kind: NodeKind
    id: Optional[int]
    name: str           # the group or the post; the application name at the root


@dataclass(frozen=True)
class AssignmentView:
    id: int
    role: AssignmentRoleView
    scope: Optional[AssignmentScopeView]    # None: hidden from the caller (as_seen_by)
    created_at: datetime
    node_visible: bool = True


# ------------------------------------------------------------------ checks
def _refuse_archived(target: User) -> None:
    """An archived user is changed only by its restore"""
    if target.is_deleted:
        raise ApiError(ErrorCode.USER_NOT_FOUND)


async def _live_role(session: AsyncSession, role_id: int) -> Role:
    role = (await session.exec(select(Role).where(col(Role.id) == role_id, not_archived(Role)))).first()
    if role is None:
        raise ApiError(ErrorCode.ROLE_NOT_FOUND, role_id=role_id)
    return role


def _require_live(role: Optional[Role], role_id: int) -> Role:
    """The role a write locked (lock_role_row), 404 when it is unknown or archived"""
    if role is None or role.is_deleted:
        raise ApiError(ErrorCode.ROLE_NOT_FOUND, role_id=role_id)
    return role


async def _check_node_live(session: AsyncSession, node: Node) -> None:
    """Spec section 6 rule 7: an unknown or archived group or post takes no assignment"""
    if node.kind == "group":
        found = (await session.exec(
            select(ScopeGroup.id).where(col(ScopeGroup.id) == node.id, not_archived(ScopeGroup))
        )).first()
        if found is None:
            raise ApiError(ErrorCode.SCOPE_GROUP_NOT_FOUND)
    elif node.kind == "post":
        found = (await session.exec(select(Post.id).where(col(Post.id) == node.id, not_archived(Post)))).first()
        if found is None:
            raise ApiError(ErrorCode.POST_NOT_FOUND, post_id=node.id)


async def _assignment_exists(session: AsyncSession, user_id: int, role_id: int, node: Node) -> bool:
    """The user already holds the role at the node (two requests may both see False: the unique index answers then)"""
    found = (await session.exec(
        select(RoleAssignment.id).where(
            col(RoleAssignment.user_id) == user_id, col(RoleAssignment.role_id) == role_id, col(RoleAssignment.scope_key) == node.key,
        )
    )).first()
    return found is not None


async def _check_not_last_of_user(session: AsyncSession, target: User, role: Role, tree_id: Optional[int] = None,
                                  system_id: Optional[int] = None) -> None:
    """Spec section 6 rule 6: a user keeps at least one assignment of either table (the one removed: tree_id or
    system_id). An assignment of an archived role grants nothing, so the last assignment of a live role stays while
    only such assignments would remain; an assignment of an archived role goes while any other assignment remains"""
    tree = (
        select(func.count()).select_from(RoleAssignment)
        .join(Role, col(Role.id) == col(RoleAssignment.role_id))
        .where(col(RoleAssignment.user_id) == target.id, col(RoleAssignment.id) != (tree_id or 0))
    )
    system = (
        select(func.count()).select_from(SystemRoleAssignment)
        .join(Role, col(Role.id) == col(SystemRoleAssignment.role_id))
        .where(col(SystemRoleAssignment.user_id) == target.id, col(SystemRoleAssignment.id) != (system_id or 0))
    )
    if not role.is_deleted:
        tree = tree.where(not_archived(Role))
        system = system.where(not_archived(Role))
    if (await session.exec(tree)).one() + (await session.exec(system)).one() == 0:
        raise ApiError(ErrorCode.LAST_ASSIGNMENT_REQUIRED)


def _check_ceiling(target: User, permissions: Iterable[str]) -> None:
    """Every tree role of a user fits the tree boundary of the user's type"""
    user_type = UserType(target.user_type)
    excess = sorted(excess_permissions(user_type, permissions, RoleKind.TREE))
    if excess:
        raise ApiError(ErrorCode.ROLE_EXCEEDS_USER_TYPE, user_type=user_type.value, excess_permissions=excess)


# ------------------------------------------------------------------ changes
async def _lock_user(session: AsyncSession, target: User) -> None:
    """SELECT ... FOR UPDATE on the target's row (nothing on sqlite), the row read again (pending changes of the
    request are flushed first): a concurrent assignment or type change of the same user waits for this transaction,
    and the checks read the user's type as committed"""
    (await session.exec(
        select(User).where(col(User.id) == target.id).with_for_update().execution_options(populate_existing=True)
    )).one()


async def create_assignment(session: AsyncSession, auth: AuthContext, target: User, role_id: int,
                            node: Node) -> RoleAssignment:
    """The assignment of the role to the target at the node, checked and added to the session (not flushed)"""
    await _lock_user(session, target)
    # The role row with a shared lock before any plain read: the read view of the write starts after both locks,
    # so a concurrent edit of the role's permissions is seen whole, before or after (R40; MariaDB 1020 otherwise)
    locked = await lock(session, select(Role).where(col(Role.id) == role_id), shared=True)
    await check_target_user(session, auth, target, Permissions.USER_UPDATE)
    _refuse_archived(target)
    role = _require_live(locked, role_id)
    if role.kind != RoleKind.TREE.value:
        raise ApiError(ErrorCode.ROLE_IS_SYSTEM, role_id=role.id)
    permissions = await role_permission_names(session, [role.id])
    check_assign_at(auth, permissions, node)
    await _check_node_live(session, node)
    _check_ceiling(target, permissions)
    if await _assignment_exists(session, target.id, role.id, node):
        raise ApiError(ErrorCode.ASSIGNMENT_EXISTS)

    assignment = RoleAssignment(user_id=target.id, role_id=role.id, created_by=auth.user.id, **scope_columns(node))
    session.add(assignment)
    logger.info(f"User {auth.user.username} assigns role {role.name} at {node.key} to user {target.id}")
    return assignment


async def delete_assignment(session: AsyncSession, auth: AuthContext, target: User, assignment_id: int) -> dict:
    """Remove one assignment of the target (written to the session, not committed). Returns a full copy of the
    removed row, every column, for the audit log."""
    await check_target_user(session, auth, target, Permissions.USER_UPDATE)
    _refuse_archived(target)
    assignment = (await session.exec(
        select(RoleAssignment).where(col(RoleAssignment.id) == assignment_id, col(RoleAssignment.user_id) == target.id)
    )).first()
    if assignment is None:
        raise ApiError(ErrorCode.ASSIGNMENT_NOT_FOUND)
    check_assign_at(auth, await removable_permissions(session, assignment.role_id, RoleKind.TREE), assignment.node)
    role = (await session.exec(select(Role).where(col(Role.id) == assignment.role_id))).one()
    await _check_not_last_of_user(session, target, role, tree_id=assignment.id)

    removed = assignment.model_dump()
    # administrator at the root is half of the administrator (system_administrator is the other half)
    anchor = role.builtin_key == BuiltinRole.ADMINISTRATOR.value and removed["scope_key"] == ROOT.key
    held_before = anchor and await holds_admin_at_root(session, auth.user.id)
    target_was_admin = anchor and await holds_admin_at_root(session, target.id)
    session.expunge(assignment)
    # A core statement: no ORM cascade or relationship bookkeeping in the async session
    await session.exec(sa_delete(RoleAssignment).where(col(RoleAssignment.id) == assignment_id))
    if anchor:
        await check_admin_kept(session, auth, held_before, target_was_admin)
    logger.info(f"User {auth.user.username} removes assignment {assignment_id} ({removed['scope_key']}) of user {target.id}")
    return removed


# ------------------------------------------------------------------ the type of a user (rule 4)
@dataclass(frozen=True)
class TypeChange:
    """What change_user_type did: the audit row and the route read it"""
    old_type: UserType
    new_type: UserType
    # One entry per assignment of the old tree base role, by id: "before" (every column) and either "after" (every
    # column: the same row with the new role, at the root for an at_root base role) or "merged_into" (the row was
    # removed, the user already held the new base role at that node: the id of that assignment)
    replaced: List[dict]
    # System base roles: the removed system assignments (every column) and the added ones (every column)
    system_removed: List[dict]
    system_added: List[dict]
    # The caller held the built-in system_administrator role before the change (check_admin_kept)
    admin_held_before: bool


async def _builtin_role(session: AsyncSession, key: BuiltinRole) -> Role:
    return (await session.exec(select(Role).where(col(Role.builtin_key) == key.value))).one()


async def _permissions_by_role(session: AsyncSession, role_ids: Iterable[int]) -> Dict[int, Set[str]]:
    ids = sorted(set(role_ids))
    by_role: Dict[int, Set[str]] = {role_id: set() for role_id in ids}
    if ids:
        rows = await session.exec(
            select(RolePermission.role_id, Permission.name)
            .join(Permission, col(Permission.id) == col(RolePermission.permission_id))
            .where(col(RolePermission.role_id).in_(ids))
        )
        for role_id, name in rows.all():
            by_role[role_id].add(name)
    return by_role


async def _check_type_ceiling(session: AsyncSession, auth: AuthContext, target: User, user_type: UserType) -> None:
    """Every assignment of the user fits the boundary of the type for its kind (a tree assignment the tree boundary,
    a system one the system boundary: what a grant puts in effect), those of archived roles included (they apply again
    when the role is restored). The refusal lists them as the caller may see them (as_seen_by)."""
    views = as_seen_by(auth, target.id, await assignment_views(session, target.id))
    system_rows = (await session.exec(
        select(SystemRoleAssignment.id, Role.id, Role.name, Role.display_name)
        .join(Role, col(Role.id) == col(SystemRoleAssignment.role_id))
        .where(col(SystemRoleAssignment.user_id) == target.id)
        .order_by(col(SystemRoleAssignment.id))
    )).all()
    by_role = await _permissions_by_role(session, [*(view.role.id for view in views), *(row[1] for row in system_rows)])
    exceeding = []
    for assignment_id, role_id, name, display_name in system_rows:
        excess = sorted(excess_permissions(user_type, by_role[role_id], RoleKind.SYSTEM))
        if excess:
            exceeding.append({
                "kind": RoleKind.SYSTEM.value,
                "id": assignment_id,
                "role": {"id": role_id, "name": name, "display_name": display_name},
                "scope": {"kind": "root", "id": None, "name": settings.app.name},
                "node_visible": True,
                "excess_permissions": excess,
            })
    for view in views:
        excess = sorted(excess_permissions(user_type, by_role[view.role.id], RoleKind.TREE))
        if excess:
            exceeding.append({
                "kind": RoleKind.TREE.value,
                "id": view.id,
                "role": {"id": view.role.id, "name": view.role.name, "display_name": view.role.display_name},
                "scope": asdict(view.scope) if view.scope is not None else None,
                "node_visible": view.node_visible,
                "excess_permissions": excess,
            })
    if exceeding:
        logger.warning(f"Refused type {user_type.value} for user {target.id}: {len(exceeding)} assignments exceed it")
        raise ApiError(ErrorCode.USER_TYPE_CEILING_EXCEEDED, user_type=user_type.value, assignments=exceeding)


async def _held_nodes(session: AsyncSession, user_id: int, role_id: int) -> Dict[str, int]:
    """scope key -> id of the user's assignments of the role (a concurrent request may add one after this read: the
    unique index answers then)"""
    return dict((await session.exec(
        select(RoleAssignment.scope_key, RoleAssignment.id)
        .where(col(RoleAssignment.user_id) == user_id, col(RoleAssignment.role_id) == role_id)
    )).all())


async def change_user_type(session: AsyncSession, auth: AuthContext, target: User, new_type: UserType,
                           target_grants: Optional[Tuple[Grant, ...]] = None) -> Optional[TypeChange]:
    """Give the target another type (written to the session and flushed, not committed). The route has run rule 2
    (check_target_user with user.update; target_grants: what it returned, read again when None) and, after this,
    ends the user's sessions and runs check_admin_kept. None when the type stays the same: nothing changes."""
    await _lock_user(session, target)
    old_type = UserType(target.user_type)
    if new_type is old_type:
        return None
    # A grant the old boundary left out and the new one lets through comes into effect: the caller holds it there
    # (for another user check_target_user asked for every permission already; this covers a change of oneself)
    grants = target_grants if target_grants is not None else await every_assignment(session, target)
    check_boundary_change(auth, grants, old_type, new_type)
    old_spec, new_spec = USER_TYPES[old_type], USER_TYPES[new_type]
    old_base = await _builtin_role(session, old_spec.tree_base.role)
    new_base = await _builtin_role(session, new_spec.tree_base.role)
    new_permissions = await role_permission_names(session, [new_base.id])
    to_root = new_spec.tree_base.at_root

    rows = (await session.exec(
        select(RoleAssignment)
        .where(col(RoleAssignment.user_id) == target.id, col(RoleAssignment.role_id) == old_base.id)
        .order_by(col(RoleAssignment.id))
    )).all()
    plan = [(row, ROOT if to_root else row.node) for row in rows]
    # The same base role at the same node: nothing to replace
    plan = [(row, node) for row, node in plan if not (row.role_id == new_base.id and row.scope_key == node.key)]
    # The bar of a new user's default assignment, whether or not anything is replaced (R29)
    default_node = ROOT if to_root else home_node(target.post_id, target.home_group_id)
    for node in (default_node, *(node for _, node in plan)):
        check_assign_at(auth, new_permissions, node)

    old_system = {base.role for base in old_spec.system_bases}
    new_system = {base.role for base in new_spec.system_bases}
    added_roles = [await _builtin_role(session, key) for key in sorted(new_system - old_system)]
    for role in added_roles:
        check_assign_at(auth, await role_permission_names(session, [role.id]), ROOT)
    admin_held_before = await holds_admin_at_root(session, auth.user.id)

    held = await _held_nodes(session, target.id, new_base.id)
    replaced: List[dict] = []
    for row, node in plan:
        before = row.model_dump()
        if node.key in held:
            session.expunge(row)
            # A core statement, like the assignment API: no ORM cascade in the async session
            await session.exec(sa_delete(RoleAssignment).where(col(RoleAssignment.id) == row.id))
            replaced.append({"before": before, "merged_into": held[node.key]})
            continue
        row.role_id = new_base.id
        for column, value in scope_columns(node).items():
            setattr(row, column, value)
        session.add(row)
        held[node.key] = row.id
        replaced.append({"before": before, "after": row.model_dump()})

    system_removed: List[dict] = []
    for key in sorted(old_system - new_system):
        role = await _builtin_role(session, key)
        for system_row in (await session.exec(select(SystemRoleAssignment).where(
                col(SystemRoleAssignment.user_id) == target.id, col(SystemRoleAssignment.role_id) == role.id))).all():
            system_removed.append(system_row.model_dump())
            session.expunge(system_row)
            await session.exec(sa_delete(SystemRoleAssignment).where(col(SystemRoleAssignment.id) == system_row.id))
    system_added: List[SystemRoleAssignment] = []
    for role in added_roles:
        exists = (await session.exec(select(SystemRoleAssignment.id).where(
            col(SystemRoleAssignment.user_id) == target.id, col(SystemRoleAssignment.role_id) == role.id))).first()
        if exists is None:
            added_row = SystemRoleAssignment(user_id=target.id, role_id=role.id, created_by=auth.user.id)
            session.add(added_row)
            system_added.append(added_row)

    target.user_type = new_type.value
    session.add(target)
    await session.flush()
    await _check_type_ceiling(session, auth, target, new_type)
    logger.info(f"User {auth.user.username} changes the type of user {target.id} from {old_type.value} to "
                f"{new_type.value} ({len(replaced)} assignments of {old_base.name} replaced, "
                f"{len(system_removed)} system assignments removed, {len(system_added)} added)")
    return TypeChange(old_type, new_type, replaced, system_removed, [row.model_dump() for row in system_added],
                      admin_held_before)


# ------------------------------------------------------------------ the base role follows the home
@dataclass(frozen=True)
class BaseRoleMove:
    """What plan_base_role_move found and checked: the base role (of the type the request leaves the user with) that
    goes from the old home to the new one"""
    role_id: int
    old_home: Node
    new_home: Node


@dataclass(frozen=True)
class MovedBaseRole:
    """What move_base_role did: the audit rows and the route read it"""
    role_id: int
    old_home: Node
    new_home: Node
    before: dict                    # the removed assignment, every column
    after: Optional[dict]           # the assignment written at the new home, every column
    merged_into: Optional[int]      # or the id of the assignment of the role the user already had there

    @property
    def entry(self) -> dict:
        """The item of moved_assignments in the user.update audit row (the form of TypeChange.replaced)"""
        if self.after is not None:
            return {"before": self.before, "after": self.after}
        return {"before": self.before, "merged_into": self.merged_into}


async def plan_base_role_move(session: AsyncSession, auth: AuthContext, target: User, old_home: Node,
                              new_home: Node, new_type: Optional[UserType] = None) -> Optional[BaseRoleMove]:
    """A home move of the target from old_home to new_home (the route has run check_target_user and the move_user
    check of the new home, and holds the locks of lock_user_and_roles (auth/roles/locks.py)): the tree base role that moves, with the
    caller able to remove its assignment at the old home and to give it at the new home (403
    grant_exceeds_own_permissions). None when nothing moves. Nothing is written.

    new_type: the type the same request changes the user to (None: target.user_type, the stored type, stays). The
    role is then the new type's base role, and the assignment at the old home is the one change_user_type will
    leave there: the old type's base role (replaced at the same node) or the new one already held."""
    old_type = UserType(target.user_type)
    base = USER_TYPES[new_type or old_type].tree_base
    if base.at_root or old_home == new_home:
        return None
    role = await _builtin_role(session, base.role)
    candidates = {role.id}
    if new_type is not None and new_type is not old_type:
        candidates.add((await _builtin_role(session, USER_TYPES[old_type].tree_base.role)).id)
    held_roles = (await session.exec(
        select(RoleAssignment.role_id).where(
            col(RoleAssignment.user_id) == target.id, col(RoleAssignment.role_id).in_(sorted(candidates)),
            col(RoleAssignment.scope_key) == old_home.key,
        ).order_by(col(RoleAssignment.role_id))
    )).all()
    if not held_roles:
        return None
    for held_role in held_roles:
        check_assign_at(auth, await removable_permissions(session, held_role, RoleKind.TREE), old_home)
    check_assign_at(auth, await role_permission_names(session, [role.id]), new_home)
    return BaseRoleMove(role.id, old_home, new_home)


async def move_base_role(session: AsyncSession, auth: AuthContext, target: User, plan: BaseRoleMove) -> MovedBaseRole:
    """Write the planned move (flushed, not committed; after change_user_type when the request changes the type):
    the assignment at the old home removed, the role given at the new home unless the user holds it there already.
    The count of the user's assignments of live roles never reaches zero: the role stays held, at the new home."""
    node = plan.new_home
    row = (await session.exec(
        select(RoleAssignment).where(
            col(RoleAssignment.user_id) == target.id, col(RoleAssignment.role_id) == plan.role_id,
            col(RoleAssignment.scope_key) == plan.old_home.key,
        )
    )).first()
    if row is None:
        raise RuntimeError("unreachable: the planned base role is held at the old home (the user is locked)")
    before = row.model_dump()
    held = (await _held_nodes(session, target.id, row.role_id)).get(node.key)
    after: Optional[dict] = None
    if held is None:
        # Written before the removal: another node, so the unique index has nothing to say, and the new assignment
        # never takes the id of the removed one (sqlite hands the highest id out again)
        added = RoleAssignment(user_id=target.id, role_id=before["role_id"], created_by=auth.user.id,
                               **scope_columns(node))
        session.add(added)
        await session.flush()
        after = added.model_dump()
    session.expunge(row)
    # A core statement, like the assignment API: no ORM cascade in the async session
    await session.exec(sa_delete(RoleAssignment).where(col(RoleAssignment.id) == before["id"]))
    logger.info(f"User {auth.user.username} moves the home of user {target.id} from {plan.old_home.key} to "
                f"{node.key}: base role assignment {before['id']} "
                + (f"merged into {held}" if after is None else f"given there as {after['id']}"))
    return MovedBaseRole(before["role_id"], plan.old_home, node, before, after, held)


# ------------------------------------------------------------------ role edits (holders of the role)
async def check_role_permissions_added(session: AsyncSession, role_id: int, added: Iterable[str]) -> None:
    """Permissions added to a role apply at once at every assignment of it, both kinds, those of archived users
    included (the restore of a user gives the role back as it is): the boundary of every holder's type for the role's
    kind must allow the added permissions (409 role_holders_exceed_user_type, every such holder listed once)."""
    added = sorted(set(added))
    if not added:
        return
    kind = RoleKind((await session.exec(select(Role.kind).where(col(Role.id) == role_id))).one())
    rows = (await session.exec(union_rows(
        select(User.id, User.username, User.user_type)
        .join(RoleAssignment, col(RoleAssignment.user_id) == col(User.id))
        .where(col(RoleAssignment.role_id) == role_id)
        .union_all(
            select(User.id, User.username, User.user_type)
            .join(SystemRoleAssignment, col(SystemRoleAssignment.user_id) == col(User.id))
            .where(col(SystemRoleAssignment.role_id) == role_id))
    ))).all()

    holders: Dict[int, dict] = {}
    for user_id, username, user_type in sorted(rows):
        excess = sorted(excess_permissions(UserType(user_type), added, kind))
        if excess and user_id not in holders:
            holders[user_id] = {"id": user_id, "username": username, "user_type": user_type, "excess_permissions": excess}
    if holders:
        logger.warning(f"Refused permissions {added} for role {role_id}: holders {sorted(holders)} cannot hold them")
        raise ApiError(ErrorCode.ROLE_HOLDERS_EXCEED_USER_TYPE, users=list(holders.values()))


# ------------------------------------------------------------------ reads
async def assignment_views(session: AsyncSession, user_id: int,
                           assignment_id: Optional[int] = None) -> List[AssignmentView]:
    """Every assignment of the user (one with assignment_id), assignments of archived roles included, by id"""
    query = (
        select(RoleAssignment, Role)
        .join(Role, col(Role.id) == col(RoleAssignment.role_id))
        .where(col(RoleAssignment.user_id) == user_id)
        .order_by(col(RoleAssignment.id))
    )
    if assignment_id is not None:
        query = query.where(col(RoleAssignment.id) == assignment_id)
    rows = (await session.exec(query)).all()

    group_ids = sorted({assignment.scope_group_id for assignment, _ in rows if assignment.scope_group_id is not None})
    post_ids = sorted({assignment.scope_post_id for assignment, _ in rows if assignment.scope_post_id is not None})
    names: Dict[str, Dict[int, str]] = {"group": {}, "post": {}}
    if group_ids:
        names["group"] = dict((await session.exec(
            select(ScopeGroup.id, ScopeGroup.name).where(col(ScopeGroup.id).in_(group_ids))
        )).all())
    if post_ids:
        names["post"] = dict((await session.exec(select(Post.id, Post.name).where(col(Post.id).in_(post_ids)))).all())

    views = []
    for assignment, role in rows:
        node = assignment.node
        name = settings.app.name if node == ROOT else names[node.kind].get(node.entity_id, "")
        views.append(AssignmentView(
            id=assignment.id,
            role=AssignmentRoleView(id=role.id, name=role.name, display_name=role.display_name,
                                    is_builtin=role.builtin_key is not None, is_deleted=role.is_deleted),
            scope=AssignmentScopeView(kind=node.kind, id=node.id, name=name),
            created_at=assignment.created_at,
        ))
    return views


def as_seen_by(auth: AuthContext, user_id: int, views: Iterable[AssignmentView]) -> List[AssignmentView]:
    """The assignments of the user as the caller may read them: the node hidden where the caller cannot see it
    (AccessControlService.node_named), the caller's own in full"""
    if user_id == auth.user.id:
        return list(views)
    return [view if view.scope is not None and AccessControlService.node_named(auth, Node(view.scope.kind, view.scope.id))
            else replace(view, scope=None, node_visible=False) for view in views]
