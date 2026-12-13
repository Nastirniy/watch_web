"""
ObservationReportFilter - Query filter for observation Excel reports.
One report row per frequency band; the query selects bands joined with their
observation (ObservationFrequencyFilter.rows_query), so archive flags and the
post scope always apply. No pagination - fetches all matching rows for export.

Band conditions: the kind (the report type's, else frequency_kind) and the center
and bandwidth ranges. band_rows matching: the rows are the bands meeting them all;
all: an observation qualifies when one band it may show meets them all, and every
band it may show (of the report type's kind) is a row. With include_deleted the
bands it may show include archived ones (rows_query), so archived bands match too;
the observation list matches active bands only.
"""

from dataclasses import dataclass
from typing import Iterable, List, Optional, Union

from pydantic import BaseModel
from sqlalchemy.orm import contains_eager
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col
from sqlmodel.sql.expression import SelectOfScalar

from app.backend.enums.general import BandRows, ObservationReportType
from app.backend.filters.observation_filter import ObservationFilterService, ObservationMatch
from app.backend.filters.observation_frequency_filter import ObservationFrequencyFilter
from app.backend.filters.simple_engine import as_criteria
from app.backend.models.observation import Observation, ObservationFrequency, SignalType
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.utils.columns import mapped_attribute


@dataclass(frozen=True, kw_only=True)
class ObservationReportCriteria(ObservationMatch):
    """What the report filters by; each API version converts its request body into it"""
    report_type: ObservationReportType
    observation_ids: Optional[List[int]] = None
    band_rows: BandRows = BandRows.MATCHING


def narrows_bands(params: ObservationReportCriteria) -> bool:
    """Whether a band condition beyond the report type's own kind is given (frequency_kind for all_fields, a center
    or bandwidth bound): without one, band_rows changes nothing"""
    own_kind = ObservationReportType(params.report_type).band_kind
    bounds = (params.frequency_center_from, params.frequency_center_to, params.bandwidth_from, params.bandwidth_to)
    return (own_kind is None and params.frequency_kind is not None) or any(b is not None for b in bounds)


def narrowing_band_conditions(params: ObservationReportCriteria) -> List[ColumnElement]:
    """The band conditions beyond the report type's own kind: frequency_kind (all_fields; a preset refuses another
    kind) and the center and bandwidth ranges. Empty exactly when narrows_bands is False."""
    own_kind = ObservationReportType(params.report_type).band_kind
    return ObservationFrequencyFilter.band_conditions(
        kind=params.frequency_kind if own_kind is None else None,
        center_from=params.frequency_center_from,
        center_to=params.frequency_center_to,
        bandwidth_from=params.bandwidth_from,
        bandwidth_to=params.bandwidth_to,
    )


class ObservationReportFilter:
    """
    The query of an observation report: band rows (the band conditions and band_rows, see the module docstring),
    observation_ids, the unit condition, and every observation filter of the list (observation_conditions), ordered
    by observed time, observation and band, with the relations the report type prints loaded (loader_options).
    No pagination: the route caps the rows (settings.reports.max_rows).
    """

    MODEL = ObservationFrequency

    @classmethod
    def build_query(
            cls,
            params: Union[ObservationReportCriteria, BaseModel],
            access_post_ids: Optional[Iterable[int]] = None,
            archived_post_ids: Optional[Iterable[int]] = None,
            *,
            unit_condition: Optional[ColumnElement],
    ) -> SelectOfScalar[ObservationFrequency]:
        """Bands matching the report filters, their observation and its report relations eager-loaded.
        access_post_ids: the posts covered (None: every post); archived_post_ids: with include_deleted, the posts
        whose archived bands and observations are included (None: every post); unit_condition: corps_ids /
        brigade_ids with placement (services/units.py observation_units_any)."""
        params = as_criteria(ObservationReportCriteria, params)
        if archived_post_ids is not None:   # read twice (the rows and the band subquery of band_rows all)
            archived_post_ids = frozenset(archived_post_ids)
        query = ObservationFrequencyFilter.rows_query(
            access_post_ids, include_deleted=params.include_deleted, archived_post_ids=archived_post_ids,
        )

        # Band filters: the report type's kind, else frequency_kind, and the ranges, all on the same band
        row_kind = ObservationFrequencyFilter.band_conditions(kind=ObservationReportType(params.report_type).band_kind)
        narrowing = narrowing_band_conditions(params)
        if params.band_rows == BandRows.ALL:
            # Every band the observation may show is a row (of the report type's kind) when one of them matches
            query = query.where(*row_kind)
            if narrowing:
                query = query.where(ObservationFrequencyFilter.observation_has_shown_band(
                    row_kind + narrowing, include_deleted=params.include_deleted, archived_post_ids=archived_post_ids,
                ))
        else:
            query = query.where(*row_kind, *narrowing)

        # Observation ID filter
        if params.observation_ids:
            query = query.where(col(Observation.id).in_(params.observation_ids))

        # Corps and brigades
        if unit_condition is not None:
            query = query.where(unit_condition)

        # Every observation-level filter: the one builder of the list and the report
        query = query.where(*ObservationFilterService.observation_conditions(params))

        # Default sort: by observation time ascending, bands of one observation together
        query = query.order_by(col(Observation.observed_at).asc(), col(Observation.id).asc(),
                               col(ObservationFrequency.id).asc())

        return query.options(*cls.loader_options(params.report_type))

    @staticmethod
    def loader_options(report_type: ObservationReportType) -> list:
        """The relations the report type prints, each loaded in one query: the joined observation fills
        ObservationFrequency.observation; a preset (a kind of band, ObservationReportType.band_kind) prints only the
        signal type of the observation, all_fields also its user, post, category, disappeared_by_user and tags (the
        users and posts with only the columns the report reads: no presence subqueries)"""
        observation = contains_eager(mapped_attribute(ObservationFrequency.observation))
        if ObservationReportType(report_type).band_kind is not None:
            return [observation.selectinload(mapped_attribute(Observation.signal_type))]
        user_columns = (mapped_attribute(User.id), mapped_attribute(User.username), mapped_attribute(User.username_alias))
        post_columns = (mapped_attribute(Post.id), mapped_attribute(Post.name), mapped_attribute(Post.code),
                        mapped_attribute(Post.group_id), mapped_attribute(Post.place_id))
        return [
            observation.selectinload(mapped_attribute(Observation.user)).load_only(*user_columns),
            observation.selectinload(mapped_attribute(Observation.disappeared_by_user)).load_only(*user_columns),
            observation.selectinload(mapped_attribute(Observation.post)).load_only(*post_columns),
            observation.selectinload(mapped_attribute(Observation.signal_type)).selectinload(
                mapped_attribute(SignalType.category)),
            observation.selectinload(mapped_attribute(Observation.tags)),
        ]
