"""The dashboard's counting rules (GET /statistics): posts, users, observations and media over the posts a caller's
statistics.view covers. Observations count by created_at (services/statistics/counts.py); users by their home node
(the UserScope the route reads from the caller's grants).
"""
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Dict, FrozenSet, List, Optional

from sqlalchemy import func, true
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from app.backend.auth.session.presence import online_user_ids_select
from app.backend.filters.user_filter import home_in
from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.services.media.jobs import poster_counts
from app.backend.services.places.area import posts_in_area
from app.backend.services.statistics.counts import PeriodObservationCounts, period_observation_counts
from app.backend.utils.columns import not_archived

if TYPE_CHECKING:
    from app.backend.auth.context import UserScope


@dataclass(frozen=True)
class PostCounts:
    total: int
    active: int
    online: int


@dataclass(frozen=True)
class UserCounts:
    total: int
    active: int
    online: int
    deleted: int


@dataclass(frozen=True)
class MediaCounts:
    count: int
    total_size_bytes: int
    posters: Dict[str, int]


@dataclass(frozen=True)
class DashboardStatistics:
    """post_ids: the posts the figures are limited to, None for every post (an empty list: no post)"""
    post_ids: Optional[List[int]]
    posts: PostCounts
    users: UserCounts
    observations: PeriodObservationCounts
    media: MediaCounts


async def _scalar(session: AsyncSession, query: SelectOfScalar[int]) -> int:
    value = (await session.exec(query)).one()
    return int(value or 0)


async def dashboard_statistics(
        session: AsyncSession,
        post_scope: Optional[FrozenSet[int]],
        user_scope: "UserScope",
        place_ids: Optional[List[int]],
        date_from: datetime,
        date_to: datetime,
) -> DashboardStatistics:
    """post_scope: the posts where the permission is in effect (None: every post, an empty set: none); user_scope: the
    users it covers by home node; place_ids narrow the posts (and the users by their home post), never widen them"""
    post_ids = sorted(post_scope) if post_scope is not None else None
    if place_ids:
        # A column filter: it narrows the posts the scope gave, never answers 403 (the scope is applied first)
        in_area = {post_id for post_id in (await session.exec(select(Post.id).where(posts_in_area(place_ids)))).all()}
        post_ids = sorted(in_area if post_scope is None else in_area & post_scope)
    # Scope conditions; an empty scope matches nothing
    in_posts = (col(Post.id).in_(post_ids),) if post_ids is not None else ()
    # An archived post is neither active nor online: post counts cover live posts only
    live_posts = (*in_posts, not_archived(Post))
    # Users by home node: where the permission covers them (a home post, a home group, none only at the root)
    users_covered = home_in(user_scope)
    in_user_posts = (users_covered,) if users_covered is not None else ()
    if place_ids:
        # Users of the posts in the area: by their home post (a home group is no post)
        in_user_posts = (*in_user_posts, col(User.post_id).in_(post_ids or []))
    in_observation_posts = (col(Observation.post_id).in_(post_ids),) if post_ids is not None else ()

    posts = PostCounts(
        total=await _scalar(session, select(func.count()).select_from(Post).where(*live_posts)),
        active=await _scalar(session, select(func.count()).select_from(Post).where(*live_posts, col(Post.is_active) == true())),
        online=await _scalar(session, select(func.count()).select_from(Post).where(*live_posts, col(Post.online_user_count) > 0)),
    )

    online_ids = online_user_ids_select()
    users = UserCounts(
        total=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, not_archived(User))),
        active=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, not_archived(User), col(User.is_active) == true())),
        online=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, not_archived(User), col(User.id).in_(online_ids))),
        deleted=await _scalar(session, select(func.count()).select_from(User).where(*in_user_posts, col(User.is_deleted) == true())),
    )

    observations = await period_observation_counts(session, post_ids, date_from, date_to)

    media_query = select(func.count(), func.coalesce(func.sum(MediaFile.file_size), 0)).where(not_archived(MediaFile))
    if post_ids is not None:
        media_query = media_query.join(Observation, col(Observation.id) == col(MediaFile.observation_id)).where(*in_observation_posts)
    media_count, media_size = (await session.exec(media_query)).one()
    media = MediaCounts(
        count=int(media_count or 0),
        total_size_bytes=int(media_size or 0),
        posters=await poster_counts(session, post_ids),
    )

    return DashboardStatistics(post_ids=post_ids, posts=posts, users=users, observations=observations, media=media)
