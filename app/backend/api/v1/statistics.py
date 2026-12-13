"""Dashboard statistics.

Figures over the posts where statistics.view is in effect (every post when it is held at the root): posts in the
scope, users statistics.view covers by their home node (a home post in the scope, a home group with it held at the
group or above it), observations and media of those posts.
"""
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, true
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.v1.models.response.statistics import (
    MediaStatistics,
    ObservationsByPost,
    ObservationStatistics,
    PostStatistics,
    StatisticsPeriod,
    StatisticsResponse,
    UserStatistics,
)
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.presence import online_user_ids_select
from app.backend.auth.require import require
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import Permissions
from app.backend.enums.routes import StatisticsRoutes
from app.backend.errors.openapi import GUARDED, problems
from app.backend.errors.problems import ApiError
from app.backend.filters.user_filter import home_in
from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.services.media.jobs import poster_counts
from app.backend.services.places.area import posts_in_area
from app.backend.utils.columns import not_archived
from app.backend.utils.validators import UtcDatetime

router = APIRouter(prefix=StatisticsRoutes.BASE.value, tags=[StatisticsRoutes.tag()])

DEFAULT_PERIOD_DAYS = 30


async def _scalar(session: AsyncSession, query: SelectOfScalar[int]) -> int:
    value = (await session.exec(query)).one()
    return int(value or 0)


@router.get(
    StatisticsRoutes.ROOT.value,
    responses=problems(ErrorCode.PERIOD_REVERSED, ErrorCode.STATS_PERIOD_OUT_OF_RANGE, *GUARDED),
)
async def get_statistics(
        *,
        date_from: Annotated[
            Optional[UtcDatetime],
            Query(description="Period start, observations by created_at (default: date_to minus 30 days)"),
        ] = None,
        date_to: Annotated[
            Optional[UtcDatetime],
            Query(description="Period end, observations by created_at (default: now)"),
        ] = None,
        place_ids: Annotated[
            Optional[List[int]],
            Query(description="Only the posts bound to these places or to a place under them (an oblast stands for "
                              "its settlements), within the posts statistics.view covers: the post, user (home post), "
                              "observation and media figures follow. Ids that are not places only narrow: never an "
                              "error, an empty result is zeros"),
        ] = None,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.STATISTICS_VIEW]))]
) -> StatisticsResponse:
    """Application statistics over the posts where statistics.view is in effect (post_ids; null: every post). The
    user figures count the users statistics.view covers by their home node: a home post among those posts, a home
    group with statistics.view held at the group or above it, users without a home only with it at the root."""
    now = datetime.now(timezone.utc)
    date_to = date_to or now
    try:
        date_from = date_from or date_to - timedelta(days=DEFAULT_PERIOD_DAYS)
    except OverflowError as exc:
        # date_to within 30 days of 0001-01-01: the default start leaves the calendar (as in the observation-stats)
        raise ApiError(ErrorCode.STATS_PERIOD_OUT_OF_RANGE) from exc
    if date_from > date_to:
        raise ApiError(ErrorCode.PERIOD_REVERSED, fields="date_from / date_to")

    scope = AccessControlService.scope_for(auth, Permissions.STATISTICS_VIEW)
    post_ids = sorted(scope) if scope is not None else None
    if place_ids:
        # A column filter: it narrows the posts the scope gave, never answers 403 (the scope is applied first)
        in_area = {post_id for post_id in (await session.exec(select(Post.id).where(posts_in_area(place_ids)))).all()}
        post_ids = sorted(in_area if scope is None else in_area & scope)
    # Scope conditions; an empty scope matches nothing
    in_posts = (col(Post.id).in_(post_ids),) if post_ids is not None else ()
    # An archived post is neither active nor online: post counts cover live posts only
    live_posts = (*in_posts, not_archived(Post))
    # Users by home node: where statistics.view covers them (a home post, a home group, none only at the root)
    users_covered = home_in(auth.user_scope(Permissions.STATISTICS_VIEW))
    in_user_posts = (users_covered,) if users_covered is not None else ()
    if place_ids:
        # Users of the posts in the area: by their home post (a home group is no post)
        in_user_posts = (*in_user_posts, col(User.post_id).in_(post_ids or []))
    in_observation_posts = (col(Observation.post_id).in_(post_ids),) if post_ids is not None else ()

    posts = PostStatistics(
        total=await _scalar(session, select(func.count()).select_from(Post).where(*live_posts)),
        active=await _scalar(session, select(func.count()).select_from(Post).where(*live_posts, col(Post.is_active) == true())),
        online=await _scalar(session, select(func.count()).select_from(Post).where(*live_posts, col(Post.online_user_count) > 0)),
    )

    online_ids = online_user_ids_select()
    users = UserStatistics(
        total=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, not_archived(User))),
        active=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, not_archived(User), col(User.is_active) == true())),
        online=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, not_archived(User), col(User.id).in_(online_ids))),
        deleted=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, col(User.is_deleted) == true())),
    )

    # Observations count by created_at (when they were recorded), not observed_at
    in_period = (col(Observation.created_at) >= date_from, col(Observation.created_at) <= date_to, *in_observation_posts)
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
    observations = ObservationStatistics(
        total_in_period=sum(count for _, count in status_rows),
        deleted_in_period=await _scalar(session, select(func.count()).select_from(Observation).where(*in_period, col(Observation.is_deleted) == true())),
        by_status={status_value: int(count) for status_value, count in status_rows},
        by_post=[ObservationsByPost(post_id=post_id, post_name=name, count=int(count)) for post_id, name, count in post_rows],
    )

    media_query = select(func.count(), func.coalesce(func.sum(MediaFile.file_size), 0)).where(not_archived(MediaFile))
    if post_ids is not None:
        media_query = media_query.join(Observation, col(Observation.id) == col(MediaFile.observation_id)).where(*in_observation_posts)
    media_count, media_size = (await session.exec(media_query)).one()
    media = MediaStatistics(
        count=int(media_count or 0),
        total_size_bytes=int(media_size or 0),
        posters=await poster_counts(session, post_ids),
    )

    return StatisticsResponse(
        generated_at=now,
        period=StatisticsPeriod(date_from=date_from, date_to=date_to),
        post_ids=post_ids,
        posts=posts,
        users=users,
        observations=observations,
        media=media,
    )
