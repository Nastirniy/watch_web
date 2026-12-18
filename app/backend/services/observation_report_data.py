"""The data of an observation report (POST /observations/report) read before the workbook is written: the band rows
with the row limit, the unit labels of each row, the labels of the units the filters name, the coverage line and the
places of the rows. The layout of the workbook is services/observation_report_service.py; the names its filter
block may print are auth/report_filter_names.py.
"""
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Sequence

from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.scope import ScopeTree
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import ObservationReportType, ScopeGroupKind
from app.backend.errors.coded import CodedError
from app.backend.filters.observation_report_filter import ObservationReportCriteria, ObservationReportFilter, ReportBand
from app.backend.services.observation_report_service import ReportCoverage
from app.backend.services.places.refs import PlaceRef, place_refs
from app.backend.services.units import (
    UnitLabel,
    coverage_units,
    observation_unit_labels,
    observation_units_any,
    unit_ids_of_kind,
    unit_labels,
)


@dataclass(frozen=True)
class ReportData:
    """What the workbook is built from, except the names of its filter block and the places: the band rows, the unit
    labels of the rows (all_fields only), the labels of the units the filters name and the coverage line"""
    frequencies: List[ReportBand]
    units: Dict[int, Dict[str, UnitLabel]]
    unit_filters: Dict[int, UnitLabel]
    coverage: ReportCoverage


async def load_report_data(
        session: AsyncSession,
        tree: ScopeTree,
        criteria: ObservationReportCriteria,
        scope: Optional[FrozenSet[int]],
        archived_post_ids: Optional[FrozenSet[int]],
        asked_units: Dict[ScopeGroupKind, Optional[List[int]]],
        max_rows: int,
) -> ReportData:
    """The rows of the report and what is printed beside them. scope: the posts where the report's rights are in
    effect (None: every post, an empty set: none); asked_units is asked_unit_ids of the narrowed filters. More than
    max_rows band rows raise REPORT_TOO_LARGE right after the read, before anything else."""
    # Plain column rows (ReportBand), not entities with relations: a 20000-row report holds a few MB, not hundreds
    frequencies = await ObservationReportFilter.load_rows(
        session, criteria, scope, archived_post_ids, limit=max_rows + 1,
        unit_condition=observation_units_any(tree, asked_units, criteria.placement),
    )
    if len(frequencies) > max_rows:
        raise CodedError(ErrorCode.REPORT_TOO_LARGE, max_rows=max_rows)
    units: Dict[int, Dict[str, UnitLabel]] = {}
    if criteria.report_type == ObservationReportType.ALL_FIELDS:      # the only report with unit columns
        units = await observation_unit_labels(
            session, tree, {band.observation.id: band.observation for band in frequencies}.values(),
            criteria.placement)
    # The filter rows name the units the narrowing kept, by the rule that kept them: node_named with each right of the
    # report (scope_group.view over the unit, or on one path with a node where the right is held: the units of the
    # caller's posts the coverage line names) or recorded on an observation the report can include. An id of another
    # kind than its field is shown as its number.
    unit_filters = await unit_labels(session, unit_ids_of_kind(tree, asked_units))

    # The units of the posts the caller reads observations of: named as the unit columns of post responses name them
    if scope is None:
        coverage = ReportCoverage(all_posts=True, post_count=0)
    else:
        covered_posts = scope - tree.archived_posts
        coverage = ReportCoverage(
            all_posts=False, post_count=len(covered_posts),
            units=tuple((await unit_labels(session, coverage_units(tree, covered_posts))).values()))
    return ReportData(frequencies=frequencies, units=units, unit_filters=unit_filters, coverage=coverage)


async def load_report_places(
        session: AsyncSession,
        frequencies: Sequence[ReportBand],
        report_type: ObservationReportType,
) -> Dict[int, PlaceRef]:
    """The places of the posts of the rows (place id -> PlaceRef), for all_fields only (the only report
    with place columns). Read after the filter names, as the route always did."""
    if report_type != ObservationReportType.ALL_FIELDS:
        return {}
    return await place_refs(session, {band.observation.post.place_id for band in frequencies
                                      if band.observation.post is not None and band.observation.post.place_id})
