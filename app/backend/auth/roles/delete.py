"""The permanent delete of a role (DELETE /roles/{id}), the only hard delete of the API: the preconditions, the full
copy of what the delete removes and the delete itself. The route locks the role first (get_role_or_404 with lock=True),
calls delete_role_rows and writes the audit row from the copy. Rules of roles and assignments live in this package; the
function never commits and never audits.
"""
from dataclasses import dataclass
from typing import Any, Dict

from loguru import logger
from sqlalchemy import delete as sa_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.errors import ErrorCode
from app.backend.errors.coded import CodedError
from app.backend.models.role import Permission, Role, RolePermission
from app.backend.models.role_assignment import RoleAssignment
from app.backend.models.system_role_assignment import SystemRoleAssignment
from app.backend.models.user import User
from app.backend.utils.columns import union_rows


@dataclass(frozen=True)
class RoleDeletion:
    """What a delete removed, for the audit row: the role's columns, `permissions` (names), `assigned_archived_users`
    ({id, username} of the archived holders), `assignments` and `system_assignments` (every column of every removed
    row)"""
    old_values: Dict[str, Any]


async def delete_role_rows(session: AsyncSession, role: Role, actor_username: str) -> RoleDeletion:
    """Delete the role, its permission grants and its assignments to archived users, after the preconditions, each
    a CodedError (409): a built-in role is never deleted (BUILTIN_ROLE_NOT_DELETABLE), the role must be archived
    (ROLE_DELETE_REQUIRES_ARCHIVE), no active user may hold it (ROLE_HAS_ACTIVE_USERS, assigned_users), no archived
    holder may be left without another assignment of either kind (LAST_ASSIGNMENT_REQUIRED). role is the row the
    caller locked. The copy is read before the first DELETE; a refusal writes nothing. Never commits, never audits."""
    role_id = role.id
    if role.builtin_key is not None:
        raise CodedError(ErrorCode.BUILTIN_ROLE_NOT_DELETABLE)
    if not role.is_deleted:
        raise CodedError(ErrorCode.ROLE_DELETE_REQUIRES_ARCHIVE)

    # union_rows: the union as a derived table (one statement, the same rows; sorted below)
    assigned = await session.exec(union_rows(
        select(User.id, User.username, User.is_deleted)
        .join(RoleAssignment, col(RoleAssignment.user_id) == col(User.id))
        .where(col(RoleAssignment.role_id) == role_id)
        .union(
            select(User.id, User.username, User.is_deleted)
            .join(SystemRoleAssignment, col(SystemRoleAssignment.user_id) == col(User.id))
            .where(col(SystemRoleAssignment.role_id) == role_id))
    ))
    assigned_rows = sorted(assigned.all())
    active_users = [{"id": uid, "username": name} for uid, name, deleted in assigned_rows if not deleted]
    if active_users:
        raise CodedError(ErrorCode.ROLE_HAS_ACTIVE_USERS, assigned_users=active_users)
    archived_users = [{"id": uid, "username": name} for uid, name, deleted in assigned_rows if deleted]
    # Spec section 6 rule 6: every archived holder keeps another assignment (of any role: a restore gives it back)
    holder_ids = [user["id"] for user in archived_users]
    kept = set(row[0] for row in (await session.exec(union_rows(
        select(RoleAssignment.user_id).where(col(RoleAssignment.user_id).in_(holder_ids), col(RoleAssignment.role_id) != role_id)
        .union(select(SystemRoleAssignment.user_id).where(col(SystemRoleAssignment.user_id).in_(holder_ids),
                                                          col(SystemRoleAssignment.role_id) != role_id))
    ))).all()) if holder_ids else set()
    stranded = [user for user in archived_users if user["id"] not in kept]
    if stranded:
        logger.warning(f"User {actor_username} tried to delete role {role_id}, the only assignment of archived "
                       f"users {[user['id'] for user in stranded]}")
        raise CodedError(ErrorCode.LAST_ASSIGNMENT_REQUIRED)
    # A full copy of every role_assignments row the delete removes: every column
    assignments = [assignment.model_dump() for assignment in (await session.exec(
        select(RoleAssignment).where(col(RoleAssignment.role_id) == role_id).order_by(col(RoleAssignment.id))
    )).all()]
    system_assignments = [assignment.model_dump() for assignment in (await session.exec(
        select(SystemRoleAssignment).where(col(SystemRoleAssignment.role_id) == role_id).order_by(col(SystemRoleAssignment.id))
    )).all()]

    permissions = await session.exec(
        select(Permission.name)
        .join(RolePermission, col(RolePermission.permission_id) == col(Permission.id))
        .where(col(RolePermission.role_id) == role_id)
        .order_by(Permission.name)
    )
    permission_names = list(permissions.all())
    old_values = {
        **role.model_dump(), "permissions": permission_names, "assigned_archived_users": archived_users,
        "assignments": assignments, "system_assignments": system_assignments,
    }

    # Core statements on purpose: no ORM cascade (no lazy loads in an async session), every row is removed explicitly
    await session.exec(sa_delete(RolePermission).where(col(RolePermission.role_id) == role_id))
    await session.exec(sa_delete(RoleAssignment).where(col(RoleAssignment.role_id) == role_id))
    await session.exec(sa_delete(SystemRoleAssignment).where(col(SystemRoleAssignment.role_id) == role_id))
    await session.exec(sa_delete(Role).where(col(Role.id) == role_id))
    return RoleDeletion(old_values=old_values)
