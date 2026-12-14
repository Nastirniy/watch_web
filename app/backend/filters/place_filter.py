"""
PlaceFilterService - Filter service for the places dictionary
"""

from dataclasses import dataclass
from typing import ClassVar, List, Optional, Union

from pydantic import BaseModel
from sqlalchemy import case
from sqlmodel import col

from app.backend.enums.general import PlaceCategory, PlaceLevel
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.models.place import Place
from app.backend.services.places.area import place_area
from app.backend.services.places.names import normalise_place_name
from app.backend.utils.columns import QueryT, not_archived

# Level order of a ranked search: the most specific place first
LEVEL_ORDER = [PlaceLevel.SETTLEMENT, PlaceLevel.CITY_DISTRICT, PlaceLevel.HROMADA, PlaceLevel.RAION,
               PlaceLevel.OBLAST]


@dataclass(frozen=True, kw_only=True)
class PlaceCriteria(ListCriteria):
    """What PlaceFilterService filters by; each API version converts its query model into it"""
    q: Optional[str] = None
    level: Optional[PlaceLevel] = None
    category: Optional[PlaceCategory] = None
    parent_id: Optional[int] = None
    place_ids: Optional[List[int]] = None
    include_deleted: bool = False


class PlaceFilterService(SimpleFilterEngine[PlaceCriteria]):
    """Filter service for Place entity"""

    MODEL = Place
    CRITERIA = PlaceCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "name", "level", "created_at", "updated_at"]

    @classmethod
    def _apply_search(cls, query: QueryT, params: PlaceCriteria) -> QueryT:
        """q matches name_search (the normalised name) as a prefix or anywhere; without a sort_by the prefix matches
        come first, then by level (settlements first), then by name"""
        if not params.q:
            return query
        needle = normalise_place_name(params.q)
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(col(Place.name_search).like(f"%{escaped}%", escape="\\"))
        if params.sort_by is not None:
            return query
        prefix = case((col(Place.name_search).like(f"{escaped}%", escape="\\"), 0), else_=1)
        level = case(*[(col(Place.level) == item.value, rank) for rank, item in enumerate(LEVEL_ORDER)],
                     else_=len(LEVEL_ORDER))
        return query.order_by(prefix, level, col(Place.name), col(Place.id))

    @classmethod
    def apply_filters(cls, query: QueryT, params: Union[PlaceCriteria, BaseModel]) -> QueryT:
        """Apply all filters from PlaceCriteria. Archived places only with include_deleted (the route requires
        place.archive for it); place_ids narrows to those places and what is under them, never an error"""
        params = cls.criteria(params)
        query = cls._apply_filters(query, params)
        query = cls._apply_search(query, params)
        if not params.q or params.sort_by is not None:
            query = cls._apply_sorting(query, params)
        return cls._apply_pagination(query, params)

    @classmethod
    def apply_filters_for_count(cls, query: QueryT, params: Union[PlaceCriteria, BaseModel]) -> QueryT:
        params = cls.criteria(params)
        return cls._apply_search(cls._apply_filters(query, params), params)

    @classmethod
    def _apply_filters(cls, query: QueryT, params: PlaceCriteria) -> QueryT:
        if not params.include_deleted:
            query = query.where(not_archived(Place))
        query = cls._apply_exact(query, col(Place.level), params.level)
        query = cls._apply_exact(query, col(Place.category), params.category)
        query = cls._apply_exact(query, col(Place.parent_id), params.parent_id)
        if params.place_ids:
            query = query.where(place_area(params.place_ids))
        return query


__all__ = ["LEVEL_ORDER", "PlaceCriteria", "PlaceFilterService"]
