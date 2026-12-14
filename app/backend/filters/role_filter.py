"""
RoleFilterService - Filter service for Role entity
"""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Iterable, List, Optional, Union

from pydantic import BaseModel
from sqlmodel import col, select

from app.backend.enums.general import Permissions, RoleKind
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.models.role import Permission, Role, RolePermission
from app.backend.utils.columns import QueryT


@dataclass(frozen=True, kw_only=True)
class RoleCriteria(ListCriteria):
    """What RoleFilterService filters by; each API version converts its query model into it"""
    id: Optional[int] = None
    include_deleted: bool = False
    name: Optional[str] = None
    name_contains: Optional[str] = None
    display_name: Optional[str] = None
    display_name_contains: Optional[str] = None
    description_contains: Optional[str] = None
    is_builtin: Optional[bool] = None
    kind: Optional[RoleKind] = None
    permissions: Optional[List[Permissions]] = None   # roles holding any of these permissions
    created_at_from: Optional[datetime] = None
    created_at_to: Optional[datetime] = None


class RoleFilterService(SimpleFilterEngine[RoleCriteria]):
    """Filter service for Role entity"""

    MODEL = Role
    CRITERIA = RoleCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "name", "display_name", "created_at", "updated_at"]

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[RoleCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None
    ) -> QueryT:
        """Apply all filters from RoleCriteria"""
        params = cls.criteria(params)
        query = cls._apply_fields(query, params)
        query = cls._apply_sorting(query, params)
        query = cls._apply_pagination(query, params)

        return query

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[RoleCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None
    ) -> QueryT:
        """Apply filters without pagination"""
        return cls._apply_fields(query, cls.criteria(params))

    @classmethod
    def _apply_fields(cls, query: QueryT, params: RoleCriteria) -> QueryT:
        """The conditions of the list and of its count"""
        query = cls._apply_soft_delete(query, params)
        query = cls._apply_exact(query, col(Role.id), params.id)
        query = cls._apply_exact(query, col(Role.name), params.name)
        query = cls._apply_contains(query, col(Role.name), params.name_contains)
        query = cls._apply_exact(query, col(Role.display_name), params.display_name)
        query = cls._apply_contains(query, col(Role.display_name), params.display_name_contains)
        query = cls._apply_contains(query, col(Role.description), params.description_contains)
        query = cls._apply_range(query, col(Role.created_at), params.created_at_from, params.created_at_to)
        query = cls._apply_builtin(query, params.is_builtin)
        query = cls._apply_exact(query, col(Role.kind), params.kind)   # the stored value of the RoleKind
        return cls._apply_permissions(query, params.permissions)

    @staticmethod
    def _apply_permissions(query: QueryT, permissions: Optional[List[Permissions]]) -> QueryT:
        """Roles holding any of the permissions (role_permissions); an unknown name matches nothing"""
        if not permissions:
            return query
        names = sorted({permission.value for permission in permissions})
        holders = (select(RolePermission.role_id)
                   .join(Permission, col(Permission.id) == col(RolePermission.permission_id))
                   .where(col(Permission.name).in_(names)))
        return query.where(col(Role.id).in_(holders))

    @staticmethod
    def _apply_builtin(query: QueryT, is_builtin: Optional[bool]) -> QueryT:
        if is_builtin is None:
            return query
        builtin_key = col(Role.builtin_key)
        return query.where(builtin_key.is_not(None) if is_builtin else builtin_key.is_(None))
