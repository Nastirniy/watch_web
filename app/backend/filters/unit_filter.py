"""
UnitFilterService - Filter service for units (corps, brigades: scope groups of one kind)
"""

from dataclasses import dataclass
from typing import ClassVar, FrozenSet, List, Optional, Union

from pydantic import BaseModel
from sqlmodel import col

from app.backend.enums.general import ScopeGroupKind
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.models.scope_group import ScopeGroup
from app.backend.utils.columns import QueryT


@dataclass(frozen=True, kw_only=True)
class UnitCriteria(ListCriteria):
    """What UnitFilterService filters by; each API version converts its query model into it"""
    id: Optional[int] = None
    name_contains: Optional[str] = None
    corps_ids: Optional[List[int]] = None   # the parent of a brigade, any of
    place_ids: Optional[List[int]] = None   # the route turns these into place_unit_ids (services/places/unit_places.py)
    include_deleted: bool = False


class UnitFilterService(SimpleFilterEngine[UnitCriteria]):
    """Filter service for units of one kind"""

    MODEL = ScopeGroup
    CRITERIA = UnitCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "name", "created_at", "updated_at"]

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[UnitCriteria, BaseModel],
        kind: ScopeGroupKind,
        visible_ids: Optional[FrozenSet[int]] = None,
        *,
        archived_ids: Optional[FrozenSet[int]],
        place_unit_ids: Optional[FrozenSet[int]] = None,
    ) -> QueryT:
        """Apply all filters from UnitCriteria to the groups of this kind. visible_ids: the groups the caller sees
        (None: every group); archived_ids: with include_deleted, the groups shown even when archived (None: every
        one)"""
        params = cls.criteria(params)
        query = cls.apply_filters_for_count(query, params, kind, visible_ids, archived_ids=archived_ids,
                                        place_unit_ids=place_unit_ids)
        query = cls._apply_sorting(query, params)
        return cls._apply_pagination(query, params)

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[UnitCriteria, BaseModel],
        kind: ScopeGroupKind,
        visible_ids: Optional[FrozenSet[int]] = None,
        *,
        archived_ids: Optional[FrozenSet[int]],
        place_unit_ids: Optional[FrozenSet[int]] = None,
    ) -> QueryT:
        """Apply filters without sorting and pagination"""
        params = cls.criteria(params)
        query = query.where(col(ScopeGroup.kind) == ScopeGroupKind(kind).value)
        if visible_ids is not None:
            query = query.where(col(ScopeGroup.id).in_(sorted(visible_ids)))
        # Archived units only on include_deleted, and only where scope_group.archive is in effect
        query = cls._apply_soft_delete(query, params, col(ScopeGroup.id), archived_ids)
        query = cls._apply_exact(query, col(ScopeGroup.id), params.id)
        query = cls._apply_in_list(query, col(ScopeGroup.parent_id), params.corps_ids)
        if place_unit_ids is not None:   # place_ids: units with a visible active post in the area
            query = query.where(col(ScopeGroup.id).in_(sorted(place_unit_ids)))
        return cls._apply_contains(query, col(ScopeGroup.name), params.name_contains)
