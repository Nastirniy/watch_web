"""
TagFilterService - Filter service for Tag entity
"""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Iterable, List, Optional, Union

from pydantic import BaseModel
from sqlmodel import col

from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.models.observation import Tag
from app.backend.utils.columns import QueryT


@dataclass(frozen=True, kw_only=True)
class TagCriteria(ListCriteria):
    """What TagFilterService filters by; each API version converts its query model into it"""
    id: Optional[int] = None
    name: Optional[str] = None
    name_contains: Optional[str] = None
    created_at_from: Optional[datetime] = None
    created_at_to: Optional[datetime] = None
    include_deleted: bool = False


class TagFilterService(SimpleFilterEngine[TagCriteria]):
    """Filter service for Tag entity"""

    MODEL = Tag
    CRITERIA = TagCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "name", "created_at"]

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[TagCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None
    ) -> QueryT:
        """Apply all filters from TagCriteria"""
        params = cls.criteria(params)

        query = cls._apply_soft_delete(query, params)

        query = cls._apply_exact(query, col(Tag.id), params.id)
        query = cls._apply_exact(query, col(Tag.name), params.name)
        query = cls._apply_contains(query, col(Tag.name), params.name_contains)
        query = cls._apply_range(query, col(Tag.created_at), params.created_at_from, params.created_at_to)

        query = cls._apply_sorting(query, params)
        query = cls._apply_pagination(query, params)

        return query

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[TagCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None
    ) -> QueryT:
        """Apply filters without pagination"""
        params = cls.criteria(params)
        query = cls._apply_soft_delete(query, params)
        query = cls._apply_exact(query, col(Tag.id), params.id)
        query = cls._apply_exact(query, col(Tag.name), params.name)
        query = cls._apply_contains(query, col(Tag.name), params.name_contains)
        query = cls._apply_range(query, col(Tag.created_at), params.created_at_from, params.created_at_to)
        return query
