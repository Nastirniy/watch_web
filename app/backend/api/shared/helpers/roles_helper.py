from typing import Dict, List, Optional, Set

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
