"""Observation counters by created_at of one post (GET /posts/{post_id}/observation-stats) or of a corps or brigade
(GET /corps/{id}/observation-stats, /brigades/{id}/observation-stats): observation_stats over a condition.

The routes count the posts where observation.view is in effect (a holder at the
root counts any post).
Archived observations are never mixed into not_archived; they are counted
separately on explicit request only. That request needs no observation.archive:
it returns counts, never archived rows.
"""
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import String, case, func, true
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import FunctionElement
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import StatsGroupBy
from app.backend.errors.coded import CodedError
from app.backend.models.observation import Observation
from app.backend.models.post import Post
from app.backend.utils.columns import not_archived
from app.backend.utils.datetime_utils import as_utc

LAST_24H = timedelta(hours=24)
DEFAULT_STATS_PERIOD = timedelta(days=30)
MAX_STATS_PERIOD = {StatsGroupBy.HOUR: timedelta(days=31), StatsGroupBy.DAY: timedelta(days=366)}


@dataclass(frozen=True, kw_only=True)
class ObservationCounts:
    """Observations by created_at; the two figures never overlap. archived is None unless requested"""
    not_archived: int
    archived: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class StatsBucket(ObservationCounts):
    start: datetime
    end: datetime


@dataclass(frozen=True, kw_only=True)
class StatsPeriod(ObservationCounts):
    date_from: datetime
    date_to: datetime
    group_by: str
    tz: str
    buckets: List[StatsBucket]


@dataclass(frozen=True, kw_only=True)
class ObservationStats:
    """The counters of a set of observations"""
    generated_at: datetime
    last_observation_at: Optional[datetime]
    days_without_observations: Optional[int]
    all_time: ObservationCounts
    last_24h: ObservationCounts
    period: StatsPeriod


@dataclass(frozen=True, kw_only=True)
class PostObservationStats(ObservationStats):
    post_id: int


class utc_hour_key(FunctionElement):
    """'YYYY-MM-DD HH' of a naive UTC datetime column, for grouping by hour in the database"""
    type = String()
    name = "utc_hour_key"
    inherit_cache = True


@compiles(utc_hour_key)
def _utc_hour_key_mysql(element: utc_hour_key, compiler: SQLCompiler, **kw: Any) -> str:
    column = list(element.clauses)[0]
    return compiler.process(func.date_format(column, "%Y-%m-%d %H"), **kw)


@compiles(utc_hour_key, "sqlite")
def _utc_hour_key_sqlite(element: utc_hour_key, compiler: SQLCompiler, **kw: Any) -> str:
    column = list(element.clauses)[0]
    return compiler.process(func.strftime("%Y-%m-%d %H", column), **kw)


def check_period(date_from: Optional[datetime], date_to: Optional[datetime], names: str) -> None:
    if date_from is not None and date_to is not None and date_from > date_to:
        raise CodedError(ErrorCode.PERIOD_REVERSED, fields=names)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise CodedError(ErrorCode.UNKNOWN_TIME_ZONE, time_zone=name) from exc


def _bucket_starts(date_from: datetime, date_to: datetime, group_by: StatsGroupBy, zone: ZoneInfo) -> List[datetime]:
    """Bucket starts (UTC) covering the period plus the end of the last bucket.
    Day buckets are calendar days of the zone, so a DST day lasts 23 or 25 hours."""
    if group_by == StatsGroupBy.HOUR:
        current = date_from.replace(minute=0, second=0, microsecond=0)
        starts = []
        while current <= date_to:
            starts.append(current)
            current += timedelta(hours=1)
        return starts + [current]
    day: date = date_from.astimezone(zone).date()
    last_day: date = date_to.astimezone(zone).date()
    starts = []
    while day <= last_day + timedelta(days=1):
        starts.append(datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc))
        day += timedelta(days=1)
    return starts


def _calendar_days_between(earlier: datetime, later: datetime, zone: ZoneInfo) -> int:
    """Calendar days of the zone between two moments: 0 on the same local date, 1 for yesterday"""
    return (later.astimezone(zone).date() - earlier.astimezone(zone).date()).days


def _count_if(condition: ColumnElement[bool]) -> ColumnElement[Any]:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


async def post_observation_stats(
        session: AsyncSession,
        post_id: int,
        date_from: Optional[datetime],
        date_to: Optional[datetime],
        group_by: StatsGroupBy,
        tz: str,
        include_archived: bool,
        now: Optional[datetime] = None,
) -> PostObservationStats:
    """The counters of one post"""
    stats = await observation_stats(
        session, col(Observation.post_id) == post_id, date_from, date_to, group_by, tz, include_archived, now=now,
    )
    return PostObservationStats(post_id=post_id, **{f.name: getattr(stats, f.name) for f in fields(stats)})


async def observation_stats(
        session: AsyncSession,
        condition: ColumnElement,
        date_from: Optional[datetime],
        date_to: Optional[datetime],
        group_by: StatsGroupBy,
        tz: str,
        include_archived: bool,
        now: Optional[datetime] = None,
        period_condition: Optional[Callable[[datetime, datetime], ColumnElement]] = None,
) -> ObservationStats:
    """The counters of the observations matching condition (a post: Observation.post_id == id; a unit: its
    observations limited to the posts the caller may count). period_condition(date_from, date_to), when given,
    replaces condition in the period series (a unit's recorded observations: a range of observation_units).
    All-time and last-24-hours figures in one query, then the period series.
    The database groups the period by UTC hour (at most 24 * 366 rows); the hours are
    then summed into buckets of the zone. Exact for zones with whole-hour offsets."""
    zone = _zone(tz)
    now = as_utc(now) or datetime.now(timezone.utc)
    date_to = as_utc(date_to) or now
    try:
        date_from = as_utc(date_from) or date_to - DEFAULT_STATS_PERIOD
    except OverflowError as exc:
        raise CodedError(ErrorCode.STATS_PERIOD_OUT_OF_RANGE) from exc
    check_period(date_from, date_to, "date_from / date_to")
    if date_to - date_from > MAX_STATS_PERIOD[group_by]:
        raise CodedError(
            ErrorCode.PERIOD_TOO_LONG, max_days=MAX_STATS_PERIOD[group_by].days, group_by=group_by.value,
        )
    # The bucket edges (and their local time in the zone) are calendar arithmetic: a period touching year 1 or 9999
    try:
        edges = _bucket_starts(date_from, date_to, group_by, zone)
        local_edges = [edge.astimezone(zone) for edge in edges]
    except OverflowError as exc:
        raise CodedError(ErrorCode.STATS_PERIOD_OUT_OF_RANGE) from exc
    of_post: List[ColumnElement[Any]] = [condition]
    if not include_archived:
        of_post.append(not_archived(Observation))

    all_time = {False: 0, True: 0}
    last_24h = {False: 0, True: 0}
    last_created: Dict[bool, Optional[datetime]] = {False: None, True: None}
    totals = (
        select(
            col(Observation.is_deleted), func.count(), _count_if(col(Observation.created_at) >= now - LAST_24H),
            func.max(col(Observation.created_at)),
        )
        .where(*of_post)
        .group_by(col(Observation.is_deleted))
    )
    for is_deleted, count, recent, latest in (await session.exec(totals)).all():
        all_time[bool(is_deleted)] = int(count)
        last_24h[bool(is_deleted)] = int(recent)
        last_created[bool(is_deleted)] = as_utc(latest)
    # Archived observations never count as the latest one
    last_observation_at = last_created[False]

    hour_key = utc_hour_key(col(Observation.created_at))
    series = (
        select(hour_key, col(Observation.is_deleted), func.count())
        .where(period_condition(date_from, date_to) if period_condition is not None else condition,
               *of_post[1:], col(Observation.created_at) >= date_from, col(Observation.created_at) <= date_to)
        .group_by(hour_key, col(Observation.is_deleted))
    )
    per_bucket = {False: [0] * (len(edges) - 1), True: [0] * (len(edges) - 1)}
    for key, is_deleted, count in (await session.exec(series)).all():
        hour = datetime.strptime(key, "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
        index = _bucket_index(edges, hour)
        if index is not None:
            per_bucket[bool(is_deleted)][index] += int(count)

    def figures(values: dict) -> dict:
        return {"not_archived": values[False], "archived": values[True] if include_archived else None}

    return ObservationStats(
        generated_at=now,
        last_observation_at=last_observation_at,
        days_without_observations=_calendar_days_between(last_observation_at, now, zone) if last_observation_at else None,
        all_time=ObservationCounts(**figures(all_time)),
        last_24h=ObservationCounts(**figures(last_24h)),
        period=StatsPeriod(
            date_from=date_from,
            date_to=date_to,
            group_by=group_by.value,
            tz=tz,
            **figures({flag: sum(values) for flag, values in per_bucket.items()}),
            buckets=[
                StatsBucket(
                    start=local_edges[i],
                    end=local_edges[i + 1],
                    **figures({flag: values[i] for flag, values in per_bucket.items()}),
                )
                for i in range(len(edges) - 1)
            ],
        ),
    )


def _bucket_index(edges: List[datetime], moment: datetime) -> Optional[int]:
    """Index of the bucket holding moment (binary search over the edges)"""
    low, high = 0, len(edges) - 1
    if moment < edges[0] or moment >= edges[-1]:
        return None
    while high - low > 1:
        middle = (low + high) // 2
        if edges[middle] <= moment:
            low = middle
        else:
            high = middle
    return low


@dataclass(frozen=True)
class PostObservationCount:
    """Not archived observations created in a period at one post"""
    post_id: int
    post_name: str
    count: int


@dataclass(frozen=True)
class PeriodObservationCounts:
    """Observations created inside a period (created_at): the not archived ones, their status split and per post,
    and the archived ones apart"""
    total_in_period: int
    deleted_in_period: int
    by_status: Dict[str, int]
    by_post: List[PostObservationCount]


async def period_observation_counts(
        session: AsyncSession,
        post_ids: Optional[Sequence[int]],
        date_from: datetime,
        date_to: datetime,
) -> PeriodObservationCounts:
    """The observations of the posts (None: every post, an empty sequence: none) created from date_from to date_to,
    by created_at, never observed_at"""
    in_posts = (col(Observation.post_id).in_(post_ids),) if post_ids is not None else ()
    in_period = (col(Observation.created_at) >= date_from, col(Observation.created_at) <= date_to, *in_posts)
    status_rows = (await session.exec(
        select(Observation.status, func.count())
        .where(*in_period, not_archived(Observation))
        .group_by(Observation.status)
    )).all()
    post_rows = (await session.exec(
        select(Post.id, Post.name, func.count(col(Observation.id)))
        .join(Observation, col(Observation.post_id) == col(Post.id))
        .where(*in_period, not_archived(Observation))
        .group_by(col(Post.id), col(Post.name))
        .order_by(func.count(col(Observation.id)).desc())
    )).all()
    deleted = (await session.exec(
        select(func.count()).select_from(Observation).where(*in_period, col(Observation.is_deleted) == true())
    )).one()
    return PeriodObservationCounts(
        total_in_period=sum(count for _, count in status_rows),
        deleted_in_period=int(deleted or 0),
        by_status={status_value: int(count) for status_value, count in status_rows},
        by_post=[PostObservationCount(post_id=post_id, post_name=name, count=int(count)) for post_id, name, count in post_rows],
    )
