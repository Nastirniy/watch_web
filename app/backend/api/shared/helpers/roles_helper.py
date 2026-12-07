from typing import Any, Dict, List, Optional, Set

import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.errors import ErrorCode
from app.backend.errors.problems import ApiError
from app.backend.models.role import Permission, Role, RolePermission
from app.backend.utils.row_locks import lock_first


async def get_role_or_404(session: AsyncSession, role_id: int, include_deleted: bool = False,
                          lock: bool = False) -> Role:
    """Get role by ID or raise 404. Soft-deleted roles are 404 unless include_deleted is set.
    lock=True: the row locked as the first statement of the write and read as committed (utils/row_locks.py), before
    the checks of any change of the role: changes of one role run one after another, each sees the one before."""
    query = select(Role).where(col(Role.id) == role_id)
    if lock:
        role = await lock_first(session, query)
    else:
        role = (await session.exec(query)).first()
    if role and role.is_deleted and not include_deleted:
        role = None
    if not role:
        raise ApiError(ErrorCode.ROLE_NOT_FOUND)
    return role


async def get_permission_or_404(session: AsyncSession, permission_id: int) -> Permission:
    """Get permission by ID or raise 404"""
    result = await session.exec(select(Permission).where(col(Permission.id) == permission_id))
    permission = result.first()
    if not permission:
        raise ApiError(ErrorCode.PERMISSION_NOT_FOUND)
    return permission


async def check_role_name_exists(session: AsyncSession, name: str, exclude_id: Optional[int] = None) -> None:
    """Check if role name already exists"""
    query = select(Role).where(col(Role.name) == name)
    if exclude_id:
        query = query.where(col(Role.id) != exclude_id)
    result = await session.exec(query)
    existing = result.first()
    if existing:
        if existing.is_deleted:
            raise ApiError(ErrorCode.ROLE_NAME_ARCHIVED, role_id=existing.id)
        raise ApiError(ErrorCode.ROLE_NAME_TAKEN)


async def permission_names_by_role(session: AsyncSession, role_ids: List[int]) -> Dict[int, Set[str]]:
    """Permission names of every given role, in one query"""
    names: Dict[int, Set[str]] = {}
    if not role_ids:
        return names
    rows = await session.exec(
        select(RolePermission.role_id, Permission.name)
        .join(Permission, col(RolePermission.permission_id) == col(Permission.id))
        .where(col(RolePermission.role_id).in_(role_ids))
    )
    for role_id, name in rows.all():
        names.setdefault(role_id, set()).add(name)
    return names


# Transitional, until a cleanup revision drops the *_v1 tables: migration 023 keeps the legacy user_roles as
# user_roles_v1 with its foreign key to roles.id (for the downgrade). A role it still names cannot be deleted on MySQL
# while those rows exist, so the permanent delete of a role removes them too (and copies them into its audit row).
LEGACY_ROLE_HOLDERS = "user_roles_v1"


def _has_table(sync_session: Session, name: str) -> bool:
    return sa.inspect(sync_session.connection()).has_table(name)


async def legacy_holder_rows(session: AsyncSession, role_id: int) -> List[Dict[str, Any]]:
    """Every column of the user_roles_v1 rows of the role; none when the table does not exist (a fresh install, or
    after the cleanup revision)"""
    if not await session.run_sync(_has_table, LEGACY_ROLE_HOLDERS):
        return []
    # Text through the session's connection (its transaction): session.exec has no typed path for a TextClause, and
    # it runs a text statement on that connection itself (no autoflush, no ORM step)
    connection = await session.connection()
    rows = await connection.execute(
        sa.text(f"SELECT * FROM {LEGACY_ROLE_HOLDERS} WHERE role_id = :role_id ORDER BY id"), {"role_id": role_id})
    return [dict(row._mapping) for row in rows]


async def delete_legacy_holder_rows(session: AsyncSession, role_id: int) -> None:
    if await session.run_sync(_has_table, LEGACY_ROLE_HOLDERS):
        connection = await session.connection()     # as legacy_holder_rows
        await connection.execute(
            sa.text(f"DELETE FROM {LEGACY_ROLE_HOLDERS} WHERE role_id = :role_id"), {"role_id": role_id})
