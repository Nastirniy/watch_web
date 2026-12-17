"""Dashboard statistics.

Figures over the posts where statistics.view is in effect (every post when it is held at the root): posts in the
scope, users statistics.view covers by their home node (a home post in the scope, a home group with it held at the
group or above it), observations and media of those posts.
"""
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Query

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.v1.models.response.statistics import (
    MediaStatistics,
    ObservationStatistics,
    PostStatistics,
    StatisticsPeriod,
    StatisticsResponse,
    UserStatistics,
)
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.require import require
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import Permissions
from app.backend.enums.routes import StatisticsRoutes
from app.backend.errors.openapi import GUARDED, problems
from app.backend.errors.problems import ApiError
from app.backend.services.dashboard_statistics import dashboard_statistics
from app.backend.utils.validators import UtcDatetime

router = APIRouter(prefix=StatisticsRoutes.BASE.value, tags=[StatisticsRoutes.tag()])

DEFAULT_PERIOD_DAYS = 30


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

    result = await dashboard_statistics(
        session,
        AccessControlService.scope_for(auth, Permissions.STATISTICS_VIEW),
        auth.user_scope(Permissions.STATISTICS_VIEW),
        place_ids,
        date_from,
        date_to,
    )
    return StatisticsResponse(
        generated_at=now,
        period=StatisticsPeriod(date_from=date_from, date_to=date_to),
        post_ids=result.post_ids,
        posts=PostStatistics.model_validate(result.posts, from_attributes=True),
        users=UserStatistics.model_validate(result.users, from_attributes=True),
        observations=ObservationStatistics.model_validate(result.observations, from_attributes=True),
        media=MediaStatistics.model_validate(result.media, from_attributes=True),
    )
