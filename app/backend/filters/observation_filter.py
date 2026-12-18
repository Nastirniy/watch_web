"""
ObservationFilterService - Filter service for Observation entity
Uses simple typed params for clear FastAPI docs
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import ClassVar, FrozenSet, Iterable, List, Optional, Union

from pydantic import BaseModel
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select

from app.backend.enums.general import ConfidenceLevel, FrequencyKind, ObservationStatus, TagMatch, UnitPlacement
from app.backend.filters.observation_frequency_filter import ObservationFrequencyFilter
from app.backend.filters.observation_tag_filter import ObservationTagFilter
from app.backend.filters.simple_engine import Column, ListCriteria, SimpleFilterEngine, stored_value
from app.backend.models.observation import Observation
from app.backend.models.post import Post
from app.backend.services.places.area import posts_in_area
from app.backend.utils.columns import QueryT, mapped_attribute


@dataclass(frozen=True, kw_only=True)
class ObservationMatch:
    """What an observation is matched by, shared by the list, search, count and the report (the unit filters
    corps_ids / brigade_ids with placement become a unit_condition in the route, services/scope/units.py)"""
    user_ids: Optional[List[int]] = None
    post_ids: Optional[List[int]] = None
    signal_type_ids: Optional[List[int]] = None
    corps_ids: Optional[List[int]] = None
    brigade_ids: Optional[List[int]] = None
    place_ids: Optional[List[int]] = None   # the post's place now, any level (services/places/area.py); only narrows
    placement: UnitPlacement = UnitPlacement.RECORDED
    statuses: Optional[List[ObservationStatus]] = None
    confidence_level: Optional[ConfidenceLevel] = None
    frequency_kind: Optional[FrequencyKind] = None      # band fields: the band code of the list and the report,
    frequency_center_from: Optional[Decimal] = None     # not observation_conditions
    frequency_center_to: Optional[Decimal] = None
    bandwidth_from: Optional[Decimal] = None
    bandwidth_to: Optional[Decimal] = None
    observed_at_from: Optional[datetime] = None
    observed_at_to: Optional[datetime] = None
    last_n_days: Optional[int] = None
    created_at_from: Optional[datetime] = None
    created_at_to: Optional[datetime] = None
    updated_at_from: Optional[datetime] = None
    updated_at_to: Optional[datetime] = None
    disappeared_at_from: Optional[datetime] = None
    disappeared_at_to: Optional[datetime] = None
    is_disappeared: Optional[bool] = None
    disappeared_by_ids: Optional[List[int]] = None
    duration_from: Optional[int] = None
    duration_to: Optional[int] = None
    comment_contains: Optional[str] = None
    tag_ids: Optional[List[int]] = None
    tag_match: TagMatch = TagMatch.ANY
    include_deleted: bool = False


@dataclass(frozen=True, kw_only=True)
class ObservationCriteria(ListCriteria, ObservationMatch):
    """What ObservationFilterService filters by; each API version converts its query model into it.
    The filters are the plurals of ObservationMatch (the names of the report body), plus id."""
    id: Optional[int] = None


class ObservationFilterService(SimpleFilterEngine[ObservationCriteria]):
    """Filter service for Observation entity"""

    MODEL = Observation
    CRITERIA = ObservationCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "observed_at", "created_at", "updated_at", "status", "post_id", "frequency_center"]
    # frequency_center is not a column of observations: an observation is sorted by the lowest
    # center among its active bands that match the band filters (frequency_kind, center and
    # bandwidth ranges). This is a correlated subquery per observation and the sort cannot use
    # an index, so it is expensive on a large table: combine it with narrowing filters and
    # pagination. Prefer observed_at / created_at for plain listings.
    EXPRESSION_SORTABLE: ClassVar[List[str]] = ["frequency_center"]

    @classmethod
    def _band_conditions(cls, params: ObservationMatch) -> list:
        return ObservationFrequencyFilter.band_conditions(
            kind=params.frequency_kind,
            center_from=params.frequency_center_from,
            center_to=params.frequency_center_to,
            bandwidth_from=params.bandwidth_from,
            bandwidth_to=params.bandwidth_to,
        )

    @classmethod
    def _sort_expression(cls, name: str, params: ObservationCriteria) -> Optional[Column]:
        if name == "frequency_center":
            return ObservationFrequencyFilter.lowest_center(cls._band_conditions(params))
        return super()._sort_expression(name, params)

    @classmethod
    def _apply_frequency_filters(cls, query: QueryT, params: ObservationMatch) -> QueryT:
        """Every band condition goes into one subquery, so they must hold for the same active band"""
        conditions = cls._band_conditions(params)
        if conditions:
            query = query.where(ObservationFrequencyFilter.observation_has_band(conditions))
        return query

    @classmethod
    def observation_conditions(cls, params: ObservationMatch) -> List[ColumnElement]:
        """The conditions on Observation of every observation-level field of ObservationMatch (no band conditions,
        scope, archive flag or units): the one builder of the list, search, count and report"""
        conditions: List[ColumnElement] = []
        if params.user_ids:
            conditions.append(col(Observation.user_id).in_(params.user_ids))
        if params.post_ids:
            conditions.append(col(Observation.post_id).in_(params.post_ids))
        if params.place_ids:
            conditions.append(col(Observation.post_id).in_(select(Post.id).where(posts_in_area(params.place_ids))))
        if params.signal_type_ids:
            conditions.append(col(Observation.signal_type_id).in_(params.signal_type_ids))
        if params.statuses is not None:   # None: no filter, an empty list: matches nothing
            conditions.append(col(Observation.status).in_([stored_value(status) for status in params.statuses]))
        if params.confidence_level:
            conditions.append(col(Observation.confidence_level) == stored_value(params.confidence_level))

        # Dates, compared as UTC instants; last_n_days replaces the observed_at range
        if params.last_n_days is not None:
            conditions.append(col(Observation.observed_at) >= cls._get_last_n_days_start(params.last_n_days))
        else:
            conditions += cls._range_conditions(col(Observation.observed_at), params.observed_at_from, params.observed_at_to)
        conditions += cls._range_conditions(col(Observation.created_at), params.created_at_from, params.created_at_to)
        conditions += cls._range_conditions(col(Observation.updated_at), params.updated_at_from, params.updated_at_to)
        conditions += cls._range_conditions(col(Observation.disappeared_at),
                                            params.disappeared_at_from, params.disappeared_at_to)

        if params.is_disappeared is True:
            conditions.append(col(Observation.disappeared_at).isnot(None))
        elif params.is_disappeared is False:
            conditions.append(col(Observation.disappeared_at).is_(None))
        if params.disappeared_by_ids:
            conditions.append(col(Observation.disappeared_by).in_(params.disappeared_by_ids))

        conditions += cls._range_conditions(col(Observation.duration_seconds), params.duration_from, params.duration_to)
        if params.comment_contains:
            conditions.append(cls._contains_condition(col(Observation.comment), params.comment_contains))
        if params.tag_ids:
            conditions.append(ObservationTagFilter.observation_has_tags(params.tag_ids, params.tag_match))
        return conditions

    @classmethod
    def _filtered(
        cls,
        query: QueryT,
        params: ObservationCriteria,
        access_post_ids: Optional[Iterable[int]],
        archived_post_ids: Optional[FrozenSet[int]],
        unit_condition: Optional[ColumnElement],
    ) -> QueryT:
        """Archive flag, post scope, units, id and every filter, without sorting or pagination"""
        # Soft delete: archived rows only with include_deleted, at archived_post_ids
        query = cls._apply_soft_delete(query, params, col(Observation.post_id), archived_post_ids)
        if access_post_ids is not None:
            query = query.where(col(Observation.post_id).in_(list(access_post_ids)))
        if unit_condition is not None:   # corps_ids / brigade_ids with placement (services/scope/units.py)
            query = query.where(unit_condition)
        query = cls._apply_exact(query, col(Observation.id), params.id)
        query = query.where(*cls.observation_conditions(params))
        return cls._apply_frequency_filters(query, params)

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[ObservationCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None,
        archived_post_ids: Optional[FrozenSet[int]] = None,
        *,
        unit_condition: Optional[ColumnElement],
    ) -> QueryT:
        """Apply all filters from ObservationCriteria. access_post_ids: the posts listed (None: every post);
        archived_post_ids: with include_deleted, the posts whose archived observations are shown (None: every post)"""
        params = cls.criteria(params)
        query = cls._filtered(query, params, access_post_ids, archived_post_ids, unit_condition)
        query = cls._apply_sorting(query, params)
        query = cls._apply_pagination(query, params)

        # Eager load relationships
        query = query.options(selectinload(mapped_attribute(Observation.media_files)))
        query = query.options(selectinload(mapped_attribute(Observation.tags)))
        query = query.options(selectinload(mapped_attribute(Observation.user)))
        query = query.options(selectinload(mapped_attribute(Observation.disappeared_by_user)))
        query = query.options(selectinload(mapped_attribute(Observation.all_frequencies)))
        return query

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[ObservationCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None,
        archived_post_ids: Optional[FrozenSet[int]] = None,
        *,
        unit_condition: Optional[ColumnElement],
    ) -> QueryT:
        """Apply filters without pagination (for counting)"""
        params = cls.criteria(params)
        return cls._filtered(query, params, access_post_ids, archived_post_ids, unit_condition)
