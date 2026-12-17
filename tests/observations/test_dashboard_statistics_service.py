"""The dashboard counting functions called directly (the world is make_statistics_world)"""
from datetime import datetime, timedelta, timezone

from app.backend.auth.context import UserScope
from app.backend.services.dashboard_statistics import (
    DashboardStatistics,
    MediaCounts,
    PostCounts,
    UserCounts,
    dashboard_statistics,
)
from app.backend.services.observation_counts import PostObservationCount, period_observation_counts
from tests.observations.helpers import make_statistics_world


def _period():
    now = datetime.now(timezone.utc)
    return now - timedelta(days=30), now + timedelta(minutes=1)


async def test_period_observation_counts_none_is_every_post(db):
    world = await make_statistics_world(db)
    counts = await period_observation_counts(db, None, *_period())
    assert counts.total_in_period == 7 and counts.deleted_in_period == 1
    assert counts.by_status == {"active": 6, "disappeared": 1}
    assert counts.by_post == [
        PostObservationCount(world.a.id, world.a.name, 4),
        PostObservationCount(world.c.id, world.c.name, 2),
        PostObservationCount(world.b.id, world.b.name, 1),
    ]


async def test_period_observation_counts_empty_list_is_zero(db):
    await make_statistics_world(db)
    counts = await period_observation_counts(db, [], *_period())
    assert (counts.total_in_period, counts.deleted_in_period, counts.by_status, counts.by_post) == (0, 0, {}, [])


async def test_period_observation_counts_follow_the_period(db):
    world = await make_statistics_world(db)
    now = datetime.now(timezone.utc)
    old = await period_observation_counts(db, [world.a.id], now - timedelta(days=90), now - timedelta(days=30))
    assert old.total_in_period == 1 and old.deleted_in_period == 0
    assert old.by_post == [PostObservationCount(world.a.id, world.a.name, 1)]


async def test_dashboard_statistics_matches_route_figures(db):
    world = await make_statistics_world(db)
    date_from, date_to = _period()
    scope = frozenset({world.a.id, world.b.id})
    result = await dashboard_statistics(db, scope, UserScope(posts=scope, groups=frozenset({world.group.id})),
                                        None, date_from, date_to)
    # online users: online_a only, the caller made no request here
    assert result == DashboardStatistics(
        post_ids=sorted(scope),
        posts=PostCounts(total=2, active=2, online=1),
        users=UserCounts(total=5, active=4, online=1, deleted=1),
        observations=await period_observation_counts(db, sorted(scope), date_from, date_to),
        media=MediaCounts(count=2, total_size_bytes=300, posters={
            "pending": 1, "processing": 0, "ready": 0, "failed": 0, "unsupported": 0, "untracked": 0}),
    )
    assert result.observations.total_in_period == 5


async def test_dashboard_statistics_empty_scope_is_not_every_post(db):
    world = await make_statistics_world(db)
    result = await dashboard_statistics(db, frozenset(), UserScope(), None, *_period())
    assert result.post_ids == []
    assert result.posts == PostCounts(0, 0, 0)
    assert result.observations.total_in_period == 0 and result.media.count == 0
    every = await dashboard_statistics(db, None, UserScope(posts=None, groups=None), None, *_period())
    assert every.post_ids is None and every.posts.total == 3
    assert world.c.id in {row.post_id for row in every.observations.by_post}
