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

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from pydantic import BaseModel
from sqlalchemy.orm import aliased, contains_eager
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import Select, SelectOfScalar

from app.backend.enums.general import BandRows, ObservationReportType
from app.backend.filters.observations.frequencies import ObservationFrequencyFilter
from app.backend.filters.observations.observations import ObservationFilterService, ObservationMatch
from app.backend.filters.simple_engine import as_criteria
from app.backend.models.observation import (
    Category,
    Observation,
    ObservationFrequency,
    ObservationTag,
    SignalType,
    Tag,
)
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.utils.columns import mapped_attribute, select_columns

# Observations whose tags one read takes (a bound-parameter list stays well under every database's limit)
_TAG_BATCH = 500


@dataclass(frozen=True, slots=True)
class ReportNamed:
    """A signal type's category or a tag as the report prints it"""
    name: str
    is_deleted: bool


@dataclass(frozen=True, slots=True)
class ReportSignalType:
    name: str
    is_deleted: bool
    category: Optional[ReportNamed]


@dataclass(frozen=True, slots=True)
class ReportPerson:
    """A user as the report prints one: the alias, else the username"""
    username: str
    username_alias: Optional[str]


@dataclass(frozen=True, slots=True)
class ReportPost:
    name: str
    code: str
    place_id: Optional[int]
    group_id: Optional[int]


@dataclass(slots=True)
class ReportObservation:
    """The columns of an observation a report row prints, with the few rows it names; the bands of one observation
    share one. Attribute names are those of Observation, which the report service reads. A preset leaves user, post,
    status and the rest at their defaults (it prints none of them)."""
    id: int
    signal_type_id: int
    post_id: int
    user_id: int
    disappeared_by: Optional[int]
    observed_at: datetime
    disappeared_at: Optional[datetime]
    comment: Optional[str]
    is_deleted: bool
    signal_type: Optional[ReportSignalType]
    status: Optional[str] = None
    confidence_level: Optional[str] = None
    duration_seconds: Optional[int] = None
    created_at: Optional[datetime] = None
    post: Optional[ReportPost] = None
    user: Optional[ReportPerson] = None
    disappeared_by_user: Optional[ReportPerson] = None
    tags: List[ReportNamed] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ReportBand:
    """One report row: a band of ReportObservation, with the attribute names of ObservationFrequency"""
    id: int
    observation_id: int
    kind: str
    link_group: Optional[int]
    frequency_min: Decimal
    frequency_max: Decimal
    frequency_center: Decimal
    bandwidth: Optional[Decimal]
    is_deleted: bool
    observation: ReportObservation


_BAND_COLUMNS = 9      # the columns of build_rows_query that belong to the band
_OBSERVATION_COLUMNS = 8   # then signal_type_id, post_id, user_id, disappeared_by, observed_at, disappeared_at, comment, is_deleted
_SIGNAL_TYPE_COLUMNS = 2   # then the signal type's name and is_deleted


def _person(username: Optional[str], alias: Optional[str]) -> Optional[ReportPerson]:
    return None if username is None else ReportPerson(username, alias)


def assemble_rows(rows: Sequence[Any], full: bool) -> List[ReportBand]:
    """ReportBand rows from the rows of build_rows_query (full: all_fields, with its extra columns). Equal values
    are one object (a signal type, a post, a user are shared by their rows), so a report holds each once."""
    shared: Dict[Tuple[Any, ...], Any] = {}

    def once(value: Any) -> Any:
        return shared.setdefault((type(value), value), value)

    observations: Dict[int, ReportObservation] = {}
    bands: List[ReportBand] = []
    for row in rows:
        band_id, observation_id, kind, link_group, low, high, center, bandwidth, band_deleted = row[:_BAND_COLUMNS]
        observation = observations.get(observation_id)
        if observation is None:
            at = _BAND_COLUMNS
            (signal_type_id, post_id, user_id, disappeared_by, observed_at, disappeared_at, comment,
             observation_deleted) = row[at:at + _OBSERVATION_COLUMNS]
            at += _OBSERVATION_COLUMNS
            type_name, type_deleted = row[at:at + _SIGNAL_TYPE_COLUMNS]
            at += _SIGNAL_TYPE_COLUMNS
            category: Optional[ReportNamed] = None
            signal_type = None
            observation = ReportObservation(
                id=observation_id, signal_type_id=signal_type_id, post_id=post_id, user_id=user_id,
                disappeared_by=disappeared_by, observed_at=observed_at,
                disappeared_at=disappeared_at, comment=comment, is_deleted=observation_deleted, signal_type=None)
            if full:
                (observation.status, observation.confidence_level,
                 observation.duration_seconds, observation.created_at,
                 category_name, category_deleted, post_name, post_code, place_id, group_id,
                 author_name, author_alias, marker_name, marker_alias) = row[at:]
                if category_name is not None:
                    category = once(ReportNamed(category_name, category_deleted))
                if post_name is not None:
                    observation.post = once(ReportPost(post_name, post_code, place_id, group_id))
                observation.user = once(_person(author_name, author_alias))
                observation.disappeared_by_user = once(_person(marker_name, marker_alias))
            if type_name is not None:
                signal_type = once(ReportSignalType(type_name, type_deleted, category))
            observation.signal_type = signal_type
            observations[observation_id] = observation
        bands.append(ReportBand(band_id, observation_id, kind, link_group, low, high, center, bandwidth, band_deleted,
                                observation))
    return bands


async def read_tags(session: AsyncSession, observation_ids: Iterable[int]) -> Dict[int, List[ReportNamed]]:
    """observation id -> its tags (by tag id), one read per _TAG_BATCH observations, never one per row"""
    ids = sorted(set(observation_ids))
    tags: Dict[int, List[ReportNamed]] = {}
    for start in range(0, len(ids), _TAG_BATCH):
        result = await session.exec(
            select(ObservationTag.observation_id, Tag.name, Tag.is_deleted)
            .join(Tag, col(Tag.id) == col(ObservationTag.tag_id))
            .where(col(ObservationTag.observation_id).in_(ids[start:start + _TAG_BATCH]))
            .order_by(col(ObservationTag.observation_id), col(Tag.id)))
        for observation_id, name, deleted in result.all():
            tags.setdefault(observation_id, []).append(ReportNamed(name, deleted))
    return tags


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
        brigade_ids with placement (services/scope/units.py observation_units_any)."""
        params, query = cls._filtered(params, access_post_ids, archived_post_ids, unit_condition)
        return query.options(*cls.loader_options(params.report_type))

    @classmethod
    def _filtered(
            cls,
            params: Union[ObservationReportCriteria, BaseModel],
            access_post_ids: Optional[Iterable[int]],
            archived_post_ids: Optional[Iterable[int]],
            unit_condition: Optional[ColumnElement],
            base: Optional[Any] = None,
    ) -> Tuple[ObservationReportCriteria, Any]:
        """The criteria as ObservationReportCriteria and the ordered query of the bands (the rows of every report,
        before the choice of what is read of them)"""
        params = as_criteria(ObservationReportCriteria, params)
        if archived_post_ids is not None:   # read twice (the rows and the band subquery of band_rows all)
            archived_post_ids = frozenset(archived_post_ids)
        if base is None:
            query = ObservationFrequencyFilter.rows_query(
                access_post_ids, include_deleted=params.include_deleted, archived_post_ids=archived_post_ids)
        else:   # the columns of build_rows_query: the same join and rules over its own select
            query = ObservationFrequencyFilter.rows_of(
                base, access_post_ids, include_deleted=params.include_deleted, archived_post_ids=archived_post_ids)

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

        return params, query

    @classmethod
    def build_rows_query(
            cls,
            params: Union[ObservationReportCriteria, BaseModel],
            access_post_ids: Optional[Iterable[int]] = None,
            archived_post_ids: Optional[Iterable[int]] = None,
            *,
            unit_condition: Optional[ColumnElement],
    ) -> Select[Any]:
        """The same rows as build_query as plain columns, no entity and no relation: the columns of the band, of its
        observation and, for what the report type prints, of its signal type (a preset: the type only; all_fields
        also its category, user, disappeared_by user and post), outer joined. Rows are read through ReportRow.
        The tags of the observations are a second read (read_tags)."""
        params = as_criteria(ObservationReportCriteria, params)
        full = ObservationReportType(params.report_type).band_kind is None
        columns: List[Any] = [
            col(ObservationFrequency.id), col(ObservationFrequency.observation_id), col(ObservationFrequency.kind),
            col(ObservationFrequency.link_group), col(ObservationFrequency.frequency_min),
            col(ObservationFrequency.frequency_max), col(ObservationFrequency.frequency_center),
            col(ObservationFrequency.bandwidth), col(ObservationFrequency.is_deleted),
            col(Observation.signal_type_id), col(Observation.post_id), col(Observation.user_id),
            col(Observation.disappeared_by), col(Observation.observed_at),
            col(Observation.disappeared_at), col(Observation.comment), col(Observation.is_deleted),
            col(SignalType.name), col(SignalType.is_deleted),
        ]
        author = aliased(User)
        marker = aliased(User)
        if full:
            columns += [
                col(Observation.status),
                col(Observation.confidence_level), col(Observation.duration_seconds), col(Observation.created_at),
                col(Category.name), col(Category.is_deleted),
                col(Post.name), col(Post.code), col(Post.place_id), col(Post.group_id),
                col(author.username), col(author.username_alias),
                col(marker.username), col(marker.username_alias),
            ]
        _, query = cls._filtered(params, access_post_ids, archived_post_ids, unit_condition, select_columns(*columns))
        query = query.outerjoin(SignalType, col(SignalType.id) == col(Observation.signal_type_id))
        if full:
            query = (query.outerjoin(Category, col(Category.id) == col(SignalType.category_id))
                     .outerjoin(Post, col(Post.id) == col(Observation.post_id))
                     .outerjoin(author, col(author.id) == col(Observation.user_id))
                     .outerjoin(marker, col(marker.id) == col(Observation.disappeared_by)))
        return query

    @classmethod
    async def load_rows(
            cls,
            session: AsyncSession,
            params: Union[ObservationReportCriteria, BaseModel],
            access_post_ids: Optional[Iterable[int]] = None,
            archived_post_ids: Optional[Iterable[int]] = None,
            *,
            limit: int,
            unit_condition: Optional[ColumnElement],
    ) -> List["ReportBand"]:
        """The bands of build_rows_query (at most limit) as ReportBand rows, bands of one observation sharing its
        ReportObservation, then the tags of all_fields in one read per _TAG_BATCH observations"""
        params = as_criteria(ObservationReportCriteria, params)
        full = ObservationReportType(params.report_type).band_kind is None
        query = cls.build_rows_query(params, access_post_ids, archived_post_ids, unit_condition=unit_condition)
        result = await session.exec(query.limit(limit))
        bands = assemble_rows(result.all(), full)
        if full:
            tags = await read_tags(session, {band.observation.id for band in bands})
            for observation in {band.observation.id: band.observation for band in bands}.values():
                observation.tags = tags.get(observation.id, [])
        return bands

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
