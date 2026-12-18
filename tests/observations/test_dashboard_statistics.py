"""GET /statistics over HTTP: every figure of the body for a scoped and a root caller (the world and its hand-worked
figures are make_statistics_world), place_ids, an empty scope and the default period"""
from datetime import datetime, timedelta

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.general import Permissions
from app.backend.enums.routes import StatisticsRoutes
from tests.helpers import give, make_group, make_user
from tests.observations.helpers import make_statistics_world

STATISTICS = V1.path(StatisticsRoutes.ROOT)
NO_POSTERS = {"pending": 0, "processing": 0, "ready": 0, "failed": 0, "unsupported": 0, "untracked": 0}


async def test_statistics_figures_for_a_scoped_caller(client, db, headers):
    world = await make_statistics_world(db)
    response = await client.get(STATISTICS, headers=headers(world.scoped))
    assert response.status_code == 200, response.text
    body = response.json()
    # the archived post is below the group: it stays in the scope, and no figure counts it
    assert body["post_ids"] == sorted([world.a.id, world.b.id, world.d.id])
    assert body["posts"] == {"total": 2, "active": 2, "online": 1}
    # the users homed at a, b and the group; online: online_a and the caller (its request)
    assert body["users"] == {"total": 5, "active": 4, "online": 2, "deleted": 1}
    assert body["observations"] == {
        "total_in_period": 5,
        "deleted_in_period": 1,
        "by_status": {"active": 4, "disappeared": 1},
        "by_post": [
            {"post_id": world.a.id, "post_name": world.a.name, "count": 4},
            {"post_id": world.b.id, "post_name": world.b.name, "count": 1},
        ],
    }
    assert body["media"] == {"count": 2, "total_size_bytes": 300, "posters": {**NO_POSTERS, "pending": 1}}


async def test_statistics_figures_for_a_root_caller(client, db, headers):
    world = await make_statistics_world(db)
    response = await client.get(STATISTICS, headers=headers(world.admin))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["post_ids"] is None
    assert body["posts"] == {"total": 3, "active": 3, "online": 1}
    # every user, the ones without a home included; online: online_a and the caller
    assert body["users"] == {"total": 8, "active": 7, "online": 2, "deleted": 1}
    assert body["observations"] == {
        "total_in_period": 7,
        "deleted_in_period": 1,
        "by_status": {"active": 6, "disappeared": 1},
        "by_post": [
            {"post_id": world.a.id, "post_name": world.a.name, "count": 4},
            {"post_id": world.c.id, "post_name": world.c.name, "count": 2},
            {"post_id": world.b.id, "post_name": world.b.name, "count": 1},
        ],
    }
    # the media of no observation counts for the root only
    assert body["media"] == {"count": 4, "total_size_bytes": 5700, "posters": {**NO_POSTERS, "pending": 1}}


async def test_statistics_place_ids_narrow_and_unknown_place_is_zeros(client, db, headers):
    world = await make_statistics_world(db)
    narrowed = (await client.get(STATISTICS, params={"place_ids": [world.place_a.id]}, headers=headers(world.scoped))).json()
    assert narrowed["post_ids"] == [world.a.id]
    assert narrowed["posts"] == {"total": 1, "active": 1, "online": 1}
    # by home post only: the user homed at the group is no user of a post
    assert narrowed["users"] == {"total": 2, "active": 2, "online": 2, "deleted": 1}
    assert narrowed["observations"]["total_in_period"] == 4
    assert [row["post_id"] for row in narrowed["observations"]["by_post"]] == [world.a.id]
    assert narrowed["media"] == {"count": 1, "total_size_bytes": 100, "posters": NO_POSTERS}

    # a place of a post outside the scope never widens it
    outside = (await client.get(STATISTICS, params={"place_ids": [world.place_a.id, 999999]}, headers=headers(world.scoped))).json()
    assert outside["post_ids"] == [world.a.id]

    for caller in (world.scoped, world.admin):
        zeros = await client.get(STATISTICS, params={"place_ids": [999999]}, headers=headers(caller))
        assert zeros.status_code == 200, zeros.text
        body = zeros.json()
        assert body["post_ids"] == []
        assert body["posts"] == {"total": 0, "active": 0, "online": 0}
        assert body["users"] == {"total": 0, "active": 0, "online": 0, "deleted": 0}
        assert body["observations"] == {"total_in_period": 0, "deleted_in_period": 0, "by_status": {}, "by_post": []}
        assert body["media"] == {"count": 0, "total_size_bytes": 0, "posters": NO_POSTERS}


async def test_statistics_empty_scope_counts_no_post(client, db, headers):
    await make_statistics_world(db)
    empty = await make_group(db)
    caller = await make_user(db, home_group_id=empty.id)
    await give(db, caller, [Permissions.STATISTICS_VIEW], Node.group(empty.id))
    response = await client.get(STATISTICS, headers=headers(caller))
    assert response.status_code == 200, response.text
    body = response.json()
    # a scope of no post is no scope of every post: the figures of posts, observations and media are zero
    assert body["post_ids"] == []
    assert body["posts"] == {"total": 0, "active": 0, "online": 0}
    assert body["observations"] == {"total_in_period": 0, "deleted_in_period": 0, "by_status": {}, "by_post": []}
    assert body["media"] == {"count": 0, "total_size_bytes": 0, "posters": NO_POSTERS}
    # the users figure follows the home node: the users homed at the granted group, the caller included
    assert body["users"] == {"total": 1, "active": 1, "online": 1, "deleted": 0}


async def test_statistics_default_period_is_30_days(client, db, headers):
    world = await make_statistics_world(db)
    period = (await client.get(STATISTICS, headers=headers(world.admin))).json()["period"]
    assert datetime.fromisoformat(period["date_to"]) - datetime.fromisoformat(period["date_from"]) == timedelta(days=30)
