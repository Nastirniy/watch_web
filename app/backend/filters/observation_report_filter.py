"""
ObservationReportFilter - Query filter for observation Excel reports.
One report row per frequency band; the query selects bands joined with their
observation (ObservationFrequencyFilter.rows_query), so archive flags and the
post scope always apply. No pagination - fetches all matching rows for export.
"""

from dataclasses import dataclass, replace
from typing import Iterable, List, Optional

from sqlalchemy.orm import contains_eager
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from app.backend.enums.general import FrequencyKind, ObservationReportType
from app.backend.models.observation import Observation, ObservationFrequency
from app.backend.filters.observation_frequency_filter import ObservationFrequencyFilter
from app.backend.filters.observation_filter import ObservationFilterService, ObservationMatch
from app.backend.filters.simple_engine import as_criteria

REPORT_TYPE_KIND = {
    ObservationReportType.RC_FREQ_PART: FrequencyKind.RC,
    ObservationReportType.VIDEO_FREQ_PART: FrequencyKind.VIDEO,
}


@dataclass(frozen=True, kw_only=True)
class ObservationReportCriteria(ObservationMatch):
    """What the report filters by; each API version converts its request body into it"""
    report_type: ObservationReportType
    observation_ids: Optional[List[int]] = None


class ObservationReportFilter:
    """
    Filter engine for observation report generation.
    Supports list-based filters (IDs, users, posts) and date ranges.
    No pagination - returns all matched bands for the report.
    """

    MODEL = ObservationFrequency

    @classmethod
    def build_query(
            cls,
            params: ObservationReportCriteria,
            access_post_ids: Optional[Iterable[int]] = None,
            archived_post_ids: Optional[Iterable[int]] = None,
            *,
            unit_condition: Optional[ColumnElement],
    ) -> Select:
        """Bands matching the report filters, their observation and its report relations eager-loaded.
        access_post_ids: the posts covered (None: every post); archived_post_ids: with include_deleted, the posts
        whose archived bands and observations are included (None: every post); unit_condition: corps_ids /
        brigade_ids with placement (services/units.py observation_units_any)."""
        params = as_criteria(ObservationReportCriteria, params)
        if params.statuses == []:   # a body with statuses: [] never filtered; keep it so
            params = replace(params, statuses=None)
        query = ObservationFrequencyFilter.rows_query(
            access_post_ids, include_deleted=params.include_deleted, archived_post_ids=archived_post_ids,
        )

        # Band filters: the report type selects the kind
        query = query.where(*ObservationFrequencyFilter.band_conditions(
            kind=REPORT_TYPE_KIND.get(params.report_type),
            center_from=params.frequency_center_from,
            center_to=params.frequency_center_to,
            bandwidth_from=params.bandwidth_from,
            bandwidth_to=params.bandwidth_to,
        ))

        # Observation ID filter
        if params.observation_ids:
            query = query.where(Observation.id.in_(params.observation_ids))

        # Corps and brigades
        if unit_condition is not None:
            query = query.where(unit_condition)

        # Every observation-level filter: the one builder of the list and the report
        query = query.where(*ObservationFilterService.observation_conditions(params))

        # Default sort: by observation time ascending, bands of one observation together
        query = query.order_by(Observation.observed_at.asc(), Observation.id.asc(), ObservationFrequency.id.asc())

        # The joined observation fills ObservationFrequency.observation; its relations load in one query each
        observation = contains_eager(ObservationFrequency.observation)
        query = query.options(
            observation.selectinload(Observation.user),
            observation.selectinload(Observation.post),
            observation.selectinload(Observation.signal_type),
            observation.selectinload(Observation.tags),
        )

        return query