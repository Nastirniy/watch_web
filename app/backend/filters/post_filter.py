"""
PostFilterService - Filter service for Post entity
"""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, FrozenSet, Iterable, List, Optional, Union

from pydantic import BaseModel
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col

from app.backend.filters.simple_engine import LIKE_ESCAPE, Column, ListCriteria, SimpleFilterEngine
from app.backend.models.post import Post
from app.backend.services.places.area import posts_in_area
from app.backend.services.places.derived import NameForm, derived_city, derived_region
from app.backend.services.places.names import normalise_place_name
from app.backend.utils.columns import QueryT


@dataclass(frozen=True, kw_only=True)
class PostCriteria(ListCriteria):
    """What PostFilterService filters by; each API version converts its query model into it"""
    id: Optional[int] = None
    name: Optional[str] = None
    name_contains: Optional[str] = None
    code: Optional[str] = None
    code_contains: Optional[str] = None
    region: Optional[str] = None
    region_contains: Optional[str] = None
    city: Optional[str] = None
    city_contains: Optional[str] = None
    description_contains: Optional[str] = None
    is_active: Optional[bool] = None
    has_online_users: Optional[bool] = None
    group_ids: Optional[List[int]] = None   # the route turns these into unit_post_ids (services/scope/units.py post_filter_of)
    corps_ids: Optional[List[int]] = None
    brigade_ids: Optional[List[int]] = None
    place_ids: Optional[List[int]] = None   # posts bound to these places or to places under them (ids only narrow)
    has_place: Optional[bool] = None
    created_at_from: Optional[datetime] = None
    created_at_to: Optional[datetime] = None
    last_user_activity_from: Optional[datetime] = None
    last_user_activity_to: Optional[datetime] = None
    user_count_from: Optional[int] = None
    user_count_to: Optional[int] = None
    include_deleted: bool = False


class PostFilterService(SimpleFilterEngine[PostCriteria]):
    """Filter service for Post entity"""

    MODEL = Post
    CRITERIA = PostCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "name", "code", "city", "created_at", "updated_at", "last_user_activity_at", "is_active", "online_user_count", "user_count"]
    EXPRESSION_SORTABLE: ClassVar[List[str]] = ["city"]   # follows the city of the post's place (its stored text without one)

    @classmethod
    def _sort_expression(cls, name: str, params: PostCriteria) -> Optional[Column]:
        if name == "city":
            return derived_city("display")
        return super()._sort_expression(name, params)

    @classmethod
    def _apply_place_text(cls, query: QueryT, expression: ColumnElement[str], exact: Optional[str],
                          contains: Optional[str]) -> QueryT:
        """A legacy region or city filter: the text compared as the place search compares names (case and apostrophe
        forms alike), on the value the response shows (the place's, else the stored text)"""
        if exact is not None:
            query = query.where(expression == normalise_place_name(exact))
        if contains:
            escaped = normalise_place_name(contains).replace(LIKE_ESCAPE, LIKE_ESCAPE * 2).replace(
                "%", LIKE_ESCAPE + "%").replace("_", LIKE_ESCAPE + "_")
            query = query.where(expression.like(f"%{escaped}%", escape=LIKE_ESCAPE))
        return query

    @classmethod
    def _apply_places(cls, query: QueryT, params: PostCriteria) -> QueryT:
        """region*, city*, place_ids and has_place"""
        form: NameForm = "search"
        query = cls._apply_place_text(query, derived_region(form), params.region, params.region_contains)
        query = cls._apply_place_text(query, derived_city(form), params.city, params.city_contains)
        if params.place_ids:
            query = query.where(posts_in_area(params.place_ids))
        if params.has_place is not None:
            query = query.where(col(Post.place_id).is_not(None) if params.has_place else col(Post.place_id).is_(None))
        return query

    @classmethod
    def _apply_has_online_users(cls, query: QueryT, value: Optional[bool]) -> QueryT:
        """Posts with (true) or without (false) a home user online now"""
        if value is None:
            return query
        return query.where(col(Post.online_user_count) > 0 if value else col(Post.online_user_count) == 0)

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[PostCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None,
        archived_post_ids: Optional[FrozenSet[int]] = None,
        *,
        unit_post_ids: Optional[FrozenSet[int]],
    ) -> QueryT:
        """Apply all filters from PostCriteria. access_post_ids: the posts the caller sees (None: every post);
        archived_post_ids: with include_deleted, the posts shown even when archived (None: every one);
        unit_post_ids: the posts of the groups asked for (group_ids, corps_ids, brigade_ids; None: no such filter)"""
        params = cls.criteria(params)

        # Archived posts only on include_deleted, and only where post.archive is in effect
        query = cls._apply_soft_delete(query, params, col(Post.id), archived_post_ids)

        # Access control (user can only see their post)
        if access_post_ids is not None:
            query = query.where(col(Post.id).in_(list(access_post_ids)))
        if unit_post_ids is not None:
            query = query.where(col(Post.id).in_(sorted(unit_post_ids)))

        # ID filter
        query = cls._apply_exact(query, col(Post.id), params.id)

        # Name filters
        query = cls._apply_exact(query, col(Post.name), params.name)
        query = cls._apply_contains(query, col(Post.name), params.name_contains)

        # Code filters
        query = cls._apply_exact(query, col(Post.code), params.code)
        query = cls._apply_contains(query, col(Post.code), params.code_contains)

        # Region, city and place filters (the legacy text filters read the value the response shows)
        query = cls._apply_places(query, params)

        # Description search
        query = cls._apply_contains(query, col(Post.description), params.description_contains)

        # Status filters
        query = cls._apply_exact(query, col(Post.is_active), params.is_active)
        query = cls._apply_has_online_users(query, params.has_online_users)

        # Date ranges
        query = cls._apply_range(query, col(Post.created_at), params.created_at_from, params.created_at_to)
        query = cls._apply_range(query, col(Post.last_user_activity_at), params.last_user_activity_from, params.last_user_activity_to)
        query = cls._apply_range(query, col(Post.user_count), params.user_count_from, params.user_count_to)

        # Sorting & pagination
        query = cls._apply_sorting(query, params)
        query = cls._apply_pagination(query, params)

        return query

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[PostCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None,
        archived_post_ids: Optional[FrozenSet[int]] = None,
        *,
        unit_post_ids: Optional[FrozenSet[int]],
    ) -> QueryT:
        """Apply filters without pagination"""
        params = cls.criteria(params)
        query = cls._apply_soft_delete(query, params, col(Post.id), archived_post_ids)
        if access_post_ids is not None:
            query = query.where(col(Post.id).in_(list(access_post_ids)))
        if unit_post_ids is not None:
            query = query.where(col(Post.id).in_(sorted(unit_post_ids)))
        query = cls._apply_exact(query, col(Post.id), params.id)
        query = cls._apply_exact(query, col(Post.name), params.name)
        query = cls._apply_contains(query, col(Post.name), params.name_contains)
        query = cls._apply_exact(query, col(Post.code), params.code)
        query = cls._apply_contains(query, col(Post.code), params.code_contains)
        query = cls._apply_places(query, params)
        query = cls._apply_contains(query, col(Post.description), params.description_contains)
        query = cls._apply_exact(query, col(Post.is_active), params.is_active)
        query = cls._apply_has_online_users(query, params.has_online_users)
        query = cls._apply_range(query, col(Post.created_at), params.created_at_from, params.created_at_to)
        query = cls._apply_range(query, col(Post.last_user_activity_at), params.last_user_activity_from, params.last_user_activity_to)
        query = cls._apply_range(query, col(Post.user_count), params.user_count_from, params.user_count_to)
        return query
