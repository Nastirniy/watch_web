"""
ScopeGroupFilterService - Filter service for ScopeGroup entity
"""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, FrozenSet, Iterable, List, Optional, Union

from pydantic import BaseModel
from sqlmodel import col

from app.backend.enums.general import ScopeGroupKind
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.models.scope_group import ScopeGroup
from app.backend.utils.columns import QueryT


@dataclass(frozen=True, kw_only=True)
class ScopeGroupCriteria(ListCriteria):
    """What ScopeGroupFilterService filters by; each API version converts its query model into it"""
    id: Optional[int] = None
    parent_ids: Optional[List[int]] = None
    kind: Optional[ScopeGroupKind] = None
    name_contains: Optional[str] = None
    description_contains: Optional[str] = None
    created_at_from: Optional[datetime] = None
    created_at_to: Optional[datetime] = None
    include_deleted: bool = False


class ScopeGroupFilterService(SimpleFilterEngine[ScopeGroupCriteria]):
    """Filter service for ScopeGroup entity"""

    MODEL = ScopeGroup
    CRITERIA = ScopeGroupCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "name", "created_at", "updated_at"]

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[ScopeGroupCriteria, BaseModel],
        group_ids: Optional[Iterable[int]] = None,
        *,
        archived_ids: Optional[FrozenSet[int]],
    ) -> QueryT:
        """Apply all filters from ScopeGroupCriteria. group_ids: the groups the caller sees (None: every group);
        archived_ids: with include_deleted, the groups shown even when archived (None: every one)"""
        params = cls.criteria(params)
        query = cls.apply_filters_for_count(query, params, group_ids, archived_ids=archived_ids)
        query = cls._apply_sorting(query, params)
        return cls._apply_pagination(query, params)

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[ScopeGroupCriteria, BaseModel],
        group_ids: Optional[Iterable[int]] = None,
        *,
        archived_ids: Optional[FrozenSet[int]],
    ) -> QueryT:
        """Apply filters without sorting and pagination"""
        params = cls.criteria(params)
        if group_ids is not None:
            query = query.where(col(ScopeGroup.id).in_(sorted(group_ids)))
        # Archived groups only on include_deleted, and only where scope_group.archive is in effect
        query = cls._apply_soft_delete(query, params, col(ScopeGroup.id), archived_ids)
        query = cls._apply_exact(query, col(ScopeGroup.id), params.id)
        query = cls._apply_in_list(query, col(ScopeGroup.parent_id), params.parent_ids)
        query = cls._apply_exact(query, col(ScopeGroup.kind), params.kind)
        query = cls._apply_contains(query, col(ScopeGroup.name), params.name_contains)
        query = cls._apply_contains(query, col(ScopeGroup.description), params.description_contains)
        return cls._apply_range(query, col(ScopeGroup.created_at), params.created_at_from, params.created_at_to)
