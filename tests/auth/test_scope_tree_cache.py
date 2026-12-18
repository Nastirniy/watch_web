"""The scope tree a process keeps between requests (auth/tree/cache.py) and the version that invalidates it
(models/scope_tree_change.py, migration 044).

A request sees every change of the tree on the very next request, with no TTL wait: post create, move, archive and
restore; group create, move and archive; the kind of a unit (corps and brigade create). Requests without a change read
the tree once. The openable nodes of X-Workspace (auth/tree/workspaces.can_open) follow the tree of the request: an unknown,
archived or foreign node answers 403 workspace_access_denied, so the status shows which tree the request had.
"""
from datetime import datetime

import pytest
from sqlalchemy import delete, insert, update
from sqlmodel import col, func, select

from app.backend.api.v1 import V1
from app.backend.auth.context import current_scope_tree, load_auth_context
from app.backend.auth.tree import cache as tree_cache
from app.backend.auth.tree.cache import SCOPE_TREE_CACHE, ScopeTreeCache, TreeVersion, read_tree_version
from app.backend.auth.tree.scope import Node
from app.backend.config import settings
from app.backend.enums.general import Permissions, UserType
from app.backend.enums.routes import AuthRoutes, BrigadeRoutes, CorpsRoutes, PostRoutes, ScopeGroupRoutes
from app.backend.models.post import Post
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.scope_tree_change import ScopeTreeChange, note_scope_tree_change
from app.backend.models.user import User
from app.backend.services.scope import tree_changes as scope_tree_changes
from app.backend.utils.columns import table_of
from tests.helpers import give, make_admin, make_group, make_place, make_post, make_user

ME = V1.path(AuthRoutes.ME)
WORK = "X-Workspace"
VIEWS = [Permissions.POST_VIEW, Permissions.SCOPE_GROUP_VIEW]
CHANGES = table_of(ScopeTreeChange)


async def _opens(client, h, key: str) -> bool:
    response = await client.get(ME, headers={**h, WORK: key})
    assert response.status_code in (200, 403), response.text
    return response.status_code == 200


async def _rows(db) -> int:
    return (await db.exec(select(func.count()).select_from(ScopeTreeChange))).one()


async def _request_tree(session_maker, user_id: int):
    """The tree get_auth_context gives a request of the user (load_auth_context on a session of its own)"""
    async with session_maker() as session:
        user = await session.get(User, user_id)
        return (await load_auth_context(session, user)).tree


async def _warm(client, h) -> int:
    """One request reads the tree; a second one reads nothing: the loads after both"""
    assert (await client.get(ME, headers=h)).status_code == 200
    loads = SCOPE_TREE_CACHE.loads
    assert (await client.get(ME, headers=h)).status_code == 200
    assert SCOPE_TREE_CACHE.loads == loads
    return loads


# ---------------------------------------------------------------- reads

async def test_requests_without_a_change_read_the_tree_once(client, db, headers):
    h = headers(await make_admin(db))
    await make_post(db)
    for _ in range(5):
        assert (await client.get(ME, headers=h)).status_code == 200
    assert SCOPE_TREE_CACHE.loads == 1


async def test_the_cached_tree_equals_the_tree_of_the_database(session_maker, db):
    group = await make_group(db, kind="corps")
    archived = await make_post(db, group_id=group.id)
    archived.is_deleted = True
    await db.commit()
    user = await make_admin(db)
    async with session_maker() as session:
        first = (await load_auth_context(session, user)).tree
    async with session_maker() as session:
        second = (await load_auth_context(session, user)).tree
        fresh = await tree_cache_free_load(session)
    assert second is first and SCOPE_TREE_CACHE.loads == 1
    assert (first.group_parent, first.post_group, first.archived_posts, first.group_kind) == (
        fresh.group_parent, fresh.post_group, fresh.archived_posts, fresh.group_kind)


async def tree_cache_free_load(session):
    from app.backend.auth.context import load_scope_tree
    return await load_scope_tree(session)


# ---------------------------------------------------------------- every kind of change, seen at the next request

async def test_post_create_archive_restore_are_seen_at_the_next_request(client, db, headers, session_maker):
    admin = await make_admin(db)
    h = headers(admin)
    loads = await _warm(client, h)

    created = await client.post(V1.path(PostRoutes.ROOT), headers=h,
                                json={"name": "Cache post", "code": "CACHE1", "place_id": (await make_place(db)).id})
    assert created.status_code in (200, 201), created.text
    key = f"p:{created.json()['id']}"
    assert await _opens(client, h, key)
    assert SCOPE_TREE_CACHE.loads == loads + 1

    post = Node.post(created.json()["id"])
    archive = await client.post(V1.path(PostRoutes.POST_ARCHIVE, post_id=post.entity_id), headers=h)
    assert archive.status_code == 200, archive.text
    assert (await _request_tree(session_maker, admin.id)).is_archived(post)
    restore = await client.post(V1.path(PostRoutes.POST_RESTORE, post_id=post.entity_id), headers=h)
    assert restore.status_code == 200, restore.text
    assert not (await _request_tree(session_maker, admin.id)).is_archived(post)
    assert SCOPE_TREE_CACHE.loads == loads + 3


async def test_post_move_is_seen_at_the_next_request(client, db, headers):
    admin = headers(await make_admin(db))
    left, right = await make_group(db), await make_group(db)
    post = await make_post(db, group_id=left.id)
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, user, VIEWS, Node.group(left.id))
    h = headers(user)
    assert await _opens(client, h, f"p:{post.id}")

    moved = await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=post.id), headers=admin,
                             json={"group_id": right.id})
    assert moved.status_code == 200, moved.text
    assert not await _opens(client, h, f"p:{post.id}")


async def test_group_create_move_archive_are_seen_at_the_next_request(client, db, headers):
    admin = headers(await make_admin(db))
    home, other = await make_group(db), await make_group(db)
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, user, VIEWS, Node.group(home.id))
    h = headers(user)
    assert (await client.get(ME, headers=h)).status_code == 200

    created = await client.post(V1.path(ScopeGroupRoutes.ROOT), headers=admin, json={"name": "Inner",
                                                                                      "parent_id": home.id})
    assert created.status_code in (200, 201), created.text
    key = f"g:{created.json()['id']}"
    assert await _opens(client, h, key)

    moved = await client.patch(V1.path(ScopeGroupRoutes.GROUP_BY_ID, group_id=created.json()["id"]), headers=admin,
                               json={"parent_id": other.id})
    assert moved.status_code == 200, moved.text
    assert not await _opens(client, h, key)

    assert await _opens(client, h, f"g:{home.id}")
    archived = await client.post(V1.path(ScopeGroupRoutes.GROUP_ARCHIVE, group_id=home.id), headers=admin)
    assert archived.status_code == 200, archived.text
    assert not await _opens(client, h, f"g:{home.id}")


async def test_the_kind_of_a_unit_is_seen_at_the_next_request(client, db, headers, session_maker):
    admin_user = await make_admin(db)
    h = headers(admin_user)
    assert (await client.get(ME, headers=h)).status_code == 200
    corps = await client.post(V1.path(CorpsRoutes.ROOT), headers=h, json={"name": "Cache corps"})
    assert corps.status_code in (200, 201), corps.text
    brigade = await client.post(V1.path(BrigadeRoutes.ROOT), headers=h,
                                json={"name": "Cache brigade", "corps_id": corps.json()["id"]})
    assert brigade.status_code in (200, 201), brigade.text
    assert await _opens(client, h, f"g:{brigade.json()['id']}")
    async with session_maker() as session:
        tree = (await load_auth_context(session, admin_user)).tree
    assert tree.group_kind[corps.json()["id"]] == "corps" and tree.group_kind[brigade.json()["id"]] == "brigade"
    assert tree.units_of_group(brigade.json()["id"]) == {"corps": corps.json()["id"], "brigade": brigade.json()["id"]}


# ---------------------------------------------------------------- the version

async def test_one_row_per_transaction_and_none_for_other_changes(db):
    before = await _rows(db)
    group = ScopeGroup(name="Rows", parent_key=0)
    db.add(group)
    await db.flush()
    db.add(Post(name="Rows post", code="ROWS1", group_id=group.id))
    await db.flush()
    await db.commit()
    assert await _rows(db) == before + 1, "one row for the transaction, however many flushes"

    post = (await db.exec(select(Post).where(col(Post.code) == "ROWS1"))).one()
    post.name = "Renamed"
    group.description = "not part of the tree"
    await db.commit()
    assert await _rows(db) == before + 1, "a change outside the tree writes no row"

    post.is_deleted = False         # the value it has: no change
    await db.commit()
    assert await _rows(db) == before + 1

    post.group_id = None
    await db.commit()
    assert await _rows(db) == before + 2
    group.kind = "corps"
    await db.commit()
    assert await _rows(db) == before + 3
    await db.delete(post)
    await db.commit()
    assert await _rows(db) == before + 4


async def test_a_core_statement_records_its_change_through_the_helper(db, session_maker):
    group = await make_group(db)
    post = await make_post(db)
    user = await make_admin(db)
    async with session_maker() as session:
        assert (await load_auth_context(session, user)).tree.post_group[post.id] is None
    await db.exec(update(Post).where(col(Post.id) == post.id).values(group_id=group.id))
    note_scope_tree_change(db)
    await db.commit()
    async with session_maker() as session:
        assert (await load_auth_context(session, user)).tree.post_group[post.id] == group.id


async def test_a_late_commit_below_the_last_id_changes_the_version(db, session_maker):
    """An id taken before a higher one and committed after it leaves MAX(id) where it was: the count of rows sees it"""
    await make_group(db)
    db.add(ScopeTreeChange())
    await db.commit()
    first = await read_tree_version(db)
    await db.commit()
    await db.exec(delete(CHANGES).where(CHANGES.c.id == first.last_id - 1))
    await db.commit()
    user = await make_admin(db)
    async with session_maker() as session:
        await load_auth_context(session, user)
    loads = SCOPE_TREE_CACHE.loads
    # the late commit: the row below the last id arrives, MAX(id) is unchanged
    await db.exec(insert(CHANGES).values(id=first.last_id - 1))
    await db.commit()
    late = await read_tree_version(db)
    await db.commit()
    assert late == first
    async with session_maker() as session:
        await load_auth_context(session, user)
    assert SCOPE_TREE_CACHE.loads == loads + 1


async def test_a_transaction_that_changed_the_tree_reads_its_own_and_caches_nothing(db, session_maker):
    user_id = (await make_admin(db)).id
    await _request_tree(session_maker, user_id)
    cached = SCOPE_TREE_CACHE.loads
    group = ScopeGroup(name="Own", parent_key=0)
    db.add(group)
    await db.flush()
    group_id = group.id
    tree = await current_scope_tree(db)
    assert group_id in tree.group_parent and SCOPE_TREE_CACHE.loads == cached + 1
    await db.rollback()
    tree = await _request_tree(session_maker, user_id)
    assert group_id not in tree.group_parent, "the rolled back group never reached the cache"


async def test_ttl_zero_reads_every_time(client, db, headers, monkeypatch):
    monkeypatch.setattr(settings.security, "scope_tree_cache_seconds", 0)
    h = headers(await make_admin(db))
    for _ in range(3):
        assert (await client.get(ME, headers=h)).status_code == 200
    assert SCOPE_TREE_CACHE.loads == 3


async def test_an_entry_past_the_ttl_is_read_again(db):
    now = [1000.0]
    cache = ScopeTreeCache(clock=lambda: now[0])
    loaded = []

    async def load():
        loaded.append(1)
        return await tree_cache_free_load(db)

    await cache.tree(db, load)
    now[0] += settings.security.scope_tree_cache_seconds - 1
    await cache.tree(db, load)
    assert len(loaded) == 1
    now[0] += 1
    await cache.tree(db, load)
    assert len(loaded) == 2 == cache.loads


async def test_an_older_snapshot_never_replaces_a_newer_entry(db, monkeypatch):
    cache = ScopeTreeCache(clock=lambda: 0.0)
    versions = iter([TreeVersion(5, 3), TreeVersion(4, 2)])

    async def version(session):
        return next(versions)
    monkeypatch.setattr(tree_cache, "read_tree_version", version)
    newer = await cache.tree(db, lambda: tree_cache_free_load(db))
    older = await cache.tree(db, lambda: tree_cache_free_load(db))
    assert older is not newer and cache._entry is not None and cache._entry.tree is newer


# ---------------------------------------------------------------- the purge

async def test_the_purge_keeps_the_newest_row_and_the_version_only_grows(db, session_maker):
    for _ in range(3):
        await make_group(db)
    await db.exec(update(CHANGES).values(created_at=datetime(2000, 1, 1)))
    await db.commit()
    rows = await _rows(db)
    before = await read_tree_version(db)
    await db.commit()
    assert rows >= 3 and before.changes == rows
    assert await scope_tree_changes.remove_old(session_maker) == rows - 1
    after = await read_tree_version(db)
    await db.commit()
    assert await _rows(db) == 2, "the newest old row and the purge's own row"
    assert after.changes == before.changes + 1 and after.last_id > before.last_id, "the purge's row counts once"
    assert await scope_tree_changes.remove_old(session_maker) == 1      # the old one; the purge's row is the newest
    assert await scope_tree_changes.remove_old(session_maker) == 0      # young rows stay
    assert await _rows(db) == 2
    assert (await read_tree_version(db)).changes == before.changes + 2, "a purged purge row passes its count on"


async def test_a_purge_that_lost_rows_to_another_worker_writes_nothing(db, session_maker, monkeypatch):
    for _ in range(3):
        await make_group(db)
    await db.exec(update(CHANGES).values(created_at=datetime(2000, 1, 1)))
    await db.commit()
    first = (await db.exec(select(func.min(col(ScopeTreeChange.id))))).one()
    await db.commit()
    before = await read_tree_version(db)
    await db.commit()
    real_delete = scope_tree_changes.delete

    rows = await _rows(db)

    def other_worker_was_first(table):
        # the first row listed is gone when the DELETE runs (another media worker removed it)
        return real_delete(table).where(CHANGES.c.id != first)
    monkeypatch.setattr(scope_tree_changes, "delete", other_worker_was_first)
    assert await scope_tree_changes.remove_old(session_maker) == 0
    assert await _rows(db) == rows and await read_tree_version(db) == before, "rolled back: nothing removed or added"


async def test_nothing_to_purge_writes_nothing(db, session_maker):
    await make_group(db)
    before = await read_tree_version(db)
    await db.commit()
    assert await scope_tree_changes.remove_old(session_maker) == 0
    assert await read_tree_version(db) == before


@pytest.mark.parametrize("seconds", [60])
async def test_the_setting_defaults_to_a_minute(seconds):
    from app.backend.config import SecurityConfig
    assert SecurityConfig().scope_tree_cache_seconds == seconds
