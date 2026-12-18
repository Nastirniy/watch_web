"""
ObservationFrequencyFilter - the only way to read observation_frequencies.

A band is visible when the band and its observation are both not archived and
the observation's post is inside the caller's scope. Archive state and post
live on observations, so every band query here joins observations; reading
the table directly would leak archived observations and other posts into
lists and reports.

Indexes used (see ObservationFrequency.__table_args__):
- (observation_id, is_deleted): bands of given observations, "has an active band" checks
- (kind, frequency_center): range filters for one kind
- (frequency_center): range filters over every kind
The join to observations goes through its primary key.
"""

from decimal import Decimal
from typing import Iterable, List, Optional, Union

from sqlalchemy import and_, func, or_
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.util import ClauseAdapter
from sqlmodel import col, select
from sqlmodel.sql.expression import SelectOfScalar

from app.backend.enums.general import FrequencyKind
from app.backend.models.observation import Observation, ObservationFrequency
from app.backend.utils.columns import QueryT, not_archived


class ObservationFrequencyFilter:
    """Query builders for frequency bands"""

    @staticmethod
    def band_conditions(
        kind: Optional[Union[FrequencyKind, str]] = None,
        center_from: Optional[Decimal] = None,
        center_to: Optional[Decimal] = None,
        bandwidth_from: Optional[Decimal] = None,
        bandwidth_to: Optional[Decimal] = None,
    ) -> List[ColumnElement]:
        """Conditions on one band; combine them in one query so they match the same band"""
        conditions: List[ColumnElement] = []
        if kind is not None:
            conditions.append(
                col(ObservationFrequency.kind) == (kind.value if isinstance(kind, FrequencyKind) else kind))
        if center_from is not None:
            conditions.append(col(ObservationFrequency.frequency_center) >= center_from)
        if center_to is not None:
            conditions.append(col(ObservationFrequency.frequency_center) <= center_to)
        if bandwidth_from is not None:
            conditions.append(col(ObservationFrequency.bandwidth) >= bandwidth_from)
        if bandwidth_to is not None:
            conditions.append(col(ObservationFrequency.bandwidth) <= bandwidth_to)
        return conditions

    @staticmethod
    def observation_has_band(conditions: List[ColumnElement]) -> ColumnElement:
        """Condition on Observation: at least one active band matches every condition"""
        return col(Observation.id).in_(
            select(ObservationFrequency.observation_id).where(
                not_archived(ObservationFrequency),
                *conditions,
            )
        )

    @staticmethod
    def lowest_center(conditions: List[ColumnElement]) -> ColumnElement:
        """Correlated scalar subquery: lowest frequency_center among the observation's active bands
        matching every condition. Used as an ORDER BY target for observations.

        Expensive on large tables: it runs once per candidate observation and the sort cannot
        use an index, so the database evaluates it for every row that passes the filters before
        LIMIT applies. Keep it behind filters (post, dates) and pagination."""
        return (
            select(func.min(ObservationFrequency.frequency_center))
            .where(
                col(ObservationFrequency.observation_id) == col(Observation.id),
                not_archived(ObservationFrequency),
                *conditions,
            )
            .correlate(Observation)
            .scalar_subquery()
        )

    @staticmethod
    def _shown(include_deleted: bool, archived_post_ids: Optional[Iterable[int]]) -> Optional[ColumnElement]:
        """The archive rule of a band and its observation (None: every band); one rule for rows_query and, with
        include_deleted, observation_has_shown_band"""
        live = and_(not_archived(ObservationFrequency), not_archived(Observation))
        if not include_deleted:
            return live
        if archived_post_ids is not None:
            archived = sorted(archived_post_ids)
            return or_(live, col(Observation.post_id).in_(archived)) if archived else live
        return None

    @staticmethod
    def observation_has_shown_band(
        conditions: List[ColumnElement],
        include_deleted: bool = False,
        archived_post_ids: Optional[Iterable[int]] = None,
    ) -> ColumnElement:
        """Condition on Observation for a query that joins it (rows_query): one band the observation may show, by
        the archive rule of rows_query, meets every condition. One correlated subquery, so the conditions hold for
        the same band; the band conditions are moved onto an alias of observation_frequencies (the outer query
        selects that table too), correlated to the outer observation only. Without include_deleted rows_query already
        requires a live observation, so the subquery carries the band's own flag only."""
        shown: Optional[ColumnElement]
        if include_deleted:
            shown = ObservationFrequencyFilter._shown(include_deleted, archived_post_ids)
        else:
            shown = not_archived(ObservationFrequency)
        if shown is not None:
            conditions = [*conditions, shown]
        # The table of the model (the mapper's local table is ObservationFrequency.__table__)
        band = sa_inspect(ObservationFrequency).local_table.alias("band")
        on_band = ClauseAdapter(band).traverse
        return (
            select(band.c.id)
            .where(band.c.observation_id == col(Observation.id), *(on_band(condition) for condition in conditions))
            .correlate(Observation)
            .exists()
        )

    @staticmethod
    def rows_query(
        access_post_ids: Optional[Iterable[int]] = None,
        include_deleted: bool = False,
        archived_post_ids: Optional[Iterable[int]] = None,
    ) -> SelectOfScalar[ObservationFrequency]:
        """Bands joined with their observation, archive flags and post scope applied.
        include_deleted also returns archived bands and bands of archived observations, at archived_post_ids only
        (None: every post)."""
        return ObservationFrequencyFilter.rows_of(
            select(ObservationFrequency), access_post_ids, include_deleted, archived_post_ids)

    @staticmethod
    def rows_of(
        query: QueryT,
        access_post_ids: Optional[Iterable[int]] = None,
        include_deleted: bool = False,
        archived_post_ids: Optional[Iterable[int]] = None,
    ) -> QueryT:
        """rows_query over a select of the caller's own columns (the band columns a report reads, no entity): the
        same join and rules, the query keeps its type"""
        query = query.select_from(ObservationFrequency).join(
            Observation, col(Observation.id) == col(ObservationFrequency.observation_id)
        )
        shown = ObservationFrequencyFilter._shown(include_deleted, archived_post_ids)
        if shown is not None:
            query = query.where(shown)
        if access_post_ids is not None:
            query = query.where(col(Observation.post_id).in_(list(access_post_ids)))
        return query

    @staticmethod
    def of_observation(observation_id: int, include_deleted: bool = False) -> SelectOfScalar[ObservationFrequency]:
        """Bands of one observation whose access was already checked by the caller"""
        query = select(ObservationFrequency).where(col(ObservationFrequency.observation_id) == observation_id)
        if not include_deleted:
            query = query.where(not_archived(ObservationFrequency))
        return query.order_by(col(ObservationFrequency.id))
