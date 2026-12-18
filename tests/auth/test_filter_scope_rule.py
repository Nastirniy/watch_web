"""The owner rule of list filters that name scope entities (post_ids; group_ids, corps_ids, brigade_ids), 2026-11-28:
the ids within the caller's rights stay and the others are dropped silently (the answer equals a request with only
the allowed ids); a field none of whose ids is within answers 403 filter_outside_scope, the same body whatever the ids
(foreign, unknown, 0 or negative: existence is never confirmed). Column-value filters (user_ids) only narrow, never
403. Routes: observations list and search, the report, media list and search, posts list and search, the posts of a
corps or a brigade."""
import io

import openpyxl
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import load_auth_context
from app.backend.auth.tree.scope import Node
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import (
    BrigadeRoutes,
    CorpsRoutes,
    MediaRoutes,
    ObservationRoutes,
    PostRoutes,
    SearchRoutes,
)
from app.backend.errors.problems import ApiError
from app.backend.models.audit import AuditLog
from tests.helpers import (
    assign,
    make_admin,
    make_dictionary,
    make_group,
    make_media,
    make_observation,
    make_post,
    make_role,
    make_user,
)

UNKNOWN = 987654
REPORT = V1.path(ObservationRoutes.REPORT)
COMMENT_HEADER = "\u041a\u043e\u043c\u0435\u043d\u0442\u0430\u0440"   # the comment column header of the report


def _list_ids(response) -> list:
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["items"] if isinstance(body, dict) else body
    if isinstance(body, dict):
        assert body["total"] == len(items)
    return sorted(item["id"] for item in items)


def _refused(response, filter_name: str) -> dict:
    """403 filter_outside_scope naming the field only; the body without the ids"""
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["code"] == "filter_outside_scope", body
    assert body["filter_name"] == filter_name
    assert "post_id" not in body and "group_id" not in body
    return body


async def _scene(db):
    """corps A > brigade A > post a; corps B > brigade B > post b; one observation and one image at each post (by an
    admin). The caller holds observation.view, media.view, post.view and export.create at post a."""
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    corps_a, corps_b = await make_group(db, kind="corps"), await make_group(db, kind="corps")
    brigade_a = await make_group(db, parent_id=corps_a.id, kind="brigade")
    brigade_b = await make_group(db, parent_id=corps_b.id, kind="brigade")
    a = await make_post(db, name="Post Alpha", group_id=brigade_a.id)
    b = await make_post(db, name="Post Bravo", group_id=brigade_b.id)
    observations, media = {}, {}
    for post in (a, b):
        observation = await make_observation(db, admin, post, ids["signal_type_id"])
        observations[post.id] = observation.id
        media[post.id] = (await make_media(db, observation, admin)).id
    caller = await make_user(db, user_type=UserType.ANALYST)
    await assign(db, caller, await make_role(db, [P.OBSERVATION_VIEW, P.MEDIA_VIEW, P.POST_VIEW, P.EXPORT_CREATE]),
                 Node.post(a.id))
    return dict(admin=admin, caller=caller, a=a, b=b, corps_a=corps_a, corps_b=corps_b, brigade_a=brigade_a,
                brigade_b=brigade_b, observations=observations, media=media)


DATA_LISTS = [
    pytest.param(V1.path(ObservationRoutes.LIST_ALL), "observations", id="observations"),
    pytest.param(V1.path(SearchRoutes.OBSERVATIONS), "observations", id="search-observations"),
    pytest.param(V1.path(MediaRoutes.ROOT), "media", id="media"),
    pytest.param(V1.path(SearchRoutes.MEDIA), "media", id="search-media"),
]


@pytest.mark.parametrize("url,rows", DATA_LISTS)
async def test_data_lists_drop_foreign_post_ids(client, db, headers, url, rows):
    s = await _scene(db)
    h = headers(s["caller"])
    own = _list_ids(await client.get(url, params={"post_ids": [s["a"].id]}, headers=h))
    assert own == [s[rows][s["a"].id]]
    mixed = await client.get(url, params={"post_ids": [s["a"].id, s["b"].id, UNKNOWN, 0, -3]}, headers=h)
    assert _list_ids(mixed) == own


@pytest.mark.parametrize("url,rows", DATA_LISTS)
async def test_data_lists_refuse_post_ids_wholly_outside(client, db, headers, url, rows):
    s = await _scene(db)
    h = headers(s["caller"])
    bodies = [_refused(await client.get(url, params={"post_ids": ids}, headers=h), "post_ids")
              for ids in ([s["b"].id], [UNKNOWN], [0], [-1], [s["b"].id, UNKNOWN])]
    assert all(body == bodies[0] for body in bodies), bodies
    assert str(s["b"].id) not in str(bodies[0]["detail"])


@pytest.mark.parametrize("url,rows", DATA_LISTS)
@pytest.mark.parametrize("field,own,foreign", [("corps_ids", "corps_a", "corps_b"),
                                               ("brigade_ids", "brigade_a", "brigade_b")])
async def test_data_lists_apply_the_rule_to_unit_ids(client, db, headers, url, rows, field, own, foreign):
    s = await _scene(db)
    h = headers(s["caller"])
    base = {"placement": "current"}
    allowed = _list_ids(await client.get(url, params={**base, field: [s[own].id]}, headers=h))
    assert allowed == [s[rows][s["a"].id]]
    mixed = await client.get(url, params={**base, field: [s[own].id, s[foreign].id, UNKNOWN, 0]}, headers=h)
    assert _list_ids(mixed) == allowed
    bodies = [_refused(await client.get(url, params={**base, field: ids}, headers=h), field)
              for ids in ([s[foreign].id], [UNKNOWN], [0], [s[foreign].id, -2])]
    assert all(body == bodies[0] for body in bodies), bodies


@pytest.mark.parametrize("url,rows", DATA_LISTS)
async def test_column_filters_never_refuse(client, db, headers, url, rows):
    """user_ids name no scope node: a foreign or unknown author only narrows (nothing here), never 403"""
    s = await _scene(db)
    h = headers(s["caller"])
    stranger = await make_user(db)
    for ids in ([stranger.id], [UNKNOWN], [0], [s["admin"].id]):
        response = await client.get(url, params={"user_ids": ids}, headers=h)
        assert response.status_code == 200, response.text
    assert _list_ids(await client.get(url, params={"user_ids": [s["admin"].id]}, headers=h)) == [s[rows][s["a"].id]]


def _data_rows(response) -> list:
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
    header = next(i for i, row in enumerate(rows) if row and COMMENT_HEADER in row)
    return rows[header:]


def _texts(response) -> set:
    sheet = openpyxl.load_workbook(io.BytesIO(response.content)).active
    return {str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value is not None}


async def _report_rows(db) -> list:
    result = await db.exec(select(AuditLog).where(col(AuditLog.event) == AuditEvent.OBSERVATION_REPORT_EXPORT.code)
                           .order_by(AuditLog.id).execution_options(populate_existing=True))
    return result.all()


async def test_report_drops_foreign_post_ids_everywhere(client, db, headers):
    """The rows, the filter block and the audit row follow the allowed ids: the dropped post is never named"""
    s = await _scene(db)
    h = headers(s["caller"])
    body = {"report_type": "all_fields"}
    own = await client.post(REPORT, json={**body, "post_ids": [s["a"].id]}, headers=h)
    mixed = await client.post(REPORT, json={**body, "post_ids": [s["a"].id, s["b"].id, UNKNOWN, 0]}, headers=h)
    assert _data_rows(mixed) == _data_rows(own)
    assert len(_data_rows(own)) == 2
    texts = _texts(mixed)
    assert not any("Post Bravo" in text or f"#{s['b'].id}" in text or f"#{UNKNOWN}" in text for text in texts), texts
    assert any("Post Alpha" in text for text in texts)
    first, second = await _report_rows(db)
    assert first.new_values["filters"] == second.new_values["filters"]
    assert second.new_values["filters"]["post_ids"] == [s["a"].id]
    assert first.scope_key == second.scope_key == Node.post(s["a"].id).key


async def test_report_drops_foreign_unit_ids(client, db, headers):
    s = await _scene(db)
    h = headers(s["caller"])
    body = {"report_type": "all_fields", "placement": "current"}
    own = await client.post(REPORT, json={**body, "corps_ids": [s["corps_a"].id]}, headers=h)
    mixed = await client.post(REPORT, json={**body, "corps_ids": [s["corps_a"].id, s["corps_b"].id, UNKNOWN]},
                              headers=h)
    assert _data_rows(mixed) == _data_rows(own)
    assert not any(f"#{s['corps_b'].id}" in text or s["corps_b"].name in text for text in _texts(mixed))
    first, second = await _report_rows(db)
    assert second.new_values["filters"]["corps_ids"] == [s["corps_a"].id]
    assert first.scope_key == second.scope_key


async def test_report_needs_both_permissions_for_a_post_to_count(client, db, headers):
    """observation.view at b without export.create there: b is outside the report's rights"""
    s = await _scene(db)
    await assign(db, s["caller"], await make_role(db, [P.OBSERVATION_VIEW]), Node.post(s["b"].id))
    h = headers(s["caller"])
    body = {"report_type": "all_fields"}
    _refused(await client.post(REPORT, json={**body, "post_ids": [s["b"].id]}, headers=h), "post_ids")
    own = await client.post(REPORT, json={**body, "post_ids": [s["a"].id]}, headers=h)
    mixed = await client.post(REPORT, json={**body, "post_ids": [s["b"].id, s["a"].id]}, headers=h)
    assert _data_rows(mixed) == _data_rows(own)


async def test_report_refuses_filters_wholly_outside(client, db, headers):
    s = await _scene(db)
    h = headers(s["caller"])
    body = {"report_type": "all_fields"}
    posts = [_refused(await client.post(REPORT, json={**body, "post_ids": ids}, headers=h), "post_ids")
             for ids in ([s["b"].id], [UNKNOWN], [0], [-1])]
    assert all(answer == posts[0] for answer in posts)
    units = [_refused(await client.post(REPORT, json={**body, "brigade_ids": ids}, headers=h), "brigade_ids")
             for ids in ([s["brigade_b"].id], [UNKNOWN], [0])]
    assert all(answer == units[0] for answer in units)
    assert await _report_rows(db) == [], "a refused report writes no audit row"


POST_LISTS = [pytest.param(V1.path(PostRoutes.ROOT), id="posts"),
              pytest.param(V1.path(SearchRoutes.POSTS), id="search-posts")]


@pytest.mark.parametrize("url", POST_LISTS)
@pytest.mark.parametrize("field,own,foreign", [("group_ids", "brigade_a", "brigade_b"),
                                               ("corps_ids", "corps_a", "corps_b"),
                                               ("brigade_ids", "brigade_a", "brigade_b")])
async def test_post_lists_apply_the_rule(client, db, headers, url, field, own, foreign):
    s = await _scene(db)
    h = headers(s["caller"])
    allowed = _list_ids(await client.get(url, params={field: [s[own].id]}, headers=h))
    assert allowed == [s["a"].id]
    mixed = await client.get(url, params={field: [s[foreign].id, s[own].id, UNKNOWN, 0]}, headers=h)
    assert _list_ids(mixed) == allowed
    bodies = [_refused(await client.get(url, params={field: ids}, headers=h), field)
              for ids in ([s[foreign].id], [UNKNOWN], [0], [-5, s[foreign].id])]
    assert all(body == bodies[0] for body in bodies), bodies


async def test_unit_post_lists_apply_the_rule(client, db, headers):
    s = await _scene(db)
    await assign(db, s["caller"], await make_role(db, [P.SCOPE_GROUP_VIEW]), Node.group(s["corps_a"].id))
    h = headers(s["caller"])
    for path in (V1.path(CorpsRoutes.CORPS_POSTS, corps_id=s["corps_a"].id),
                 V1.path(BrigadeRoutes.BRIGADE_POSTS, brigade_id=s["brigade_a"].id)):
        allowed = _list_ids(await client.get(path, params={"group_ids": [s["brigade_a"].id]}, headers=h))
        assert allowed == [s["a"].id]
        mixed = await client.get(path, params={"group_ids": [s["brigade_a"].id, s["brigade_b"].id]}, headers=h)
        assert _list_ids(mixed) == allowed
        _refused(await client.get(path, params={"group_ids": [s["brigade_b"].id]}, headers=h), "group_ids")
        _refused(await client.get(path, params={"corps_ids": [UNKNOWN]}, headers=h), "corps_ids")


async def test_each_field_stands_alone(client, db, headers):
    """corps_ids inside does not carry a brigade_ids field wholly outside: dropping every id of a field would widen
    the list"""
    s = await _scene(db)
    h = headers(s["caller"])
    url = V1.path(ObservationRoutes.LIST_ALL)
    params = {"placement": "current", "corps_ids": [s["corps_a"].id], "brigade_ids": [s["brigade_b"].id]}
    _refused(await client.get(url, params=params, headers=h), "brigade_ids")


async def test_a_root_holder_is_refused_unknown_ids_only(client, db, headers):
    """Unknown ids count as outside for everyone; next to a known id they are dropped"""
    s = await _scene(db)
    h = headers(s["admin"])
    url = V1.path(ObservationRoutes.LIST_ALL)
    _refused(await client.get(url, params={"post_ids": [UNKNOWN]}, headers=h), "post_ids")
    _refused(await client.get(url, params={"corps_ids": [UNKNOWN, 0]}, headers=h), "corps_ids")
    both = _list_ids(await client.get(url, params={"post_ids": [s["a"].id, s["b"].id, UNKNOWN]}, headers=h))
    assert both == sorted(s["observations"].values())


async def test_narrow_helpers(db):
    """The helpers keep the order of the allowed ids, drop duplicates, and answer None when nothing was asked"""
    s = await _scene(db)
    auth = await load_auth_context(db, s["caller"])
    a, b = s["a"].id, s["b"].id
    assert AccessControlService.narrow_post_ids(auth, None, P.OBSERVATION_VIEW) is None
    assert AccessControlService.narrow_post_ids(auth, [], P.OBSERVATION_VIEW) is None
    assert AccessControlService.narrow_post_ids(auth, [b, a, a, UNKNOWN], P.OBSERVATION_VIEW) == [a]
    with pytest.raises(ApiError):
        AccessControlService.narrow_post_ids(auth, [b], P.OBSERVATION_VIEW)
    groups = [s["corps_b"].id, s["brigade_a"].id, s["corps_a"].id, s["brigade_a"].id]
    assert AccessControlService.narrow_group_ids(auth, groups, P.POST_VIEW, filter_name="group_ids") == \
        [s["brigade_a"].id, s["corps_a"].id]
    with pytest.raises(ApiError):
        AccessControlService.narrow_group_ids(auth, [s["corps_b"].id], P.POST_VIEW, filter_name="group_ids")


async def test_resolve_scope_many_never_leaves_the_permissions_posts(db):
    """Defense in depth: even raw ids that were never narrowed cannot widen the scope past posts_with"""
    s = await _scene(db)
    auth = await load_auth_context(db, s["caller"])
    a, b = s["a"].id, s["b"].id
    assert AccessControlService.resolve_scope_many(auth, P.OBSERVATION_VIEW, [a, b, UNKNOWN]) == frozenset({a})
    assert AccessControlService.resolve_scope_many(auth, P.OBSERVATION_VIEW, [b, UNKNOWN]) == frozenset()
    assert AccessControlService.resolve_scope_many(auth, P.OBSERVATION_VIEW, None) == frozenset({a})
    root = await load_auth_context(db, s["admin"])
    assert AccessControlService.resolve_scope_many(root, P.OBSERVATION_VIEW, [a, b]) == frozenset({a, b})


async def _archive_post(db, post):
    post.is_deleted = True
    db.add(post)
    await db.commit()


async def test_post_ids_of_archived_posts_follow_where_the_grant_applies(client, db, headers):
    """A grant at a group keeps applying at an archived post below it (the post stays within, with include_deleted
    its archived observations too); a grant on the archived post itself stops applying (outside: dropped, alone 403)"""
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    group = await make_group(db)
    under = await make_post(db, name="Archived under group", group_id=group.id)
    direct = await make_post(db, name="Archived direct")
    live = await make_post(db, name="Live")
    observations = {post.id: (await make_observation(db, admin, post, ids["signal_type_id"])).id
                    for post in (under, direct, live)}
    archived_one = await make_observation(db, admin, under, ids["signal_type_id"])
    archived_one.is_deleted = True
    db.add(archived_one)
    await db.commit()
    rights = [P.OBSERVATION_VIEW, P.OBSERVATION_ARCHIVE]
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, rights), Node.group(group.id))
    await assign(db, caller, await make_role(db, rights), Node.post(direct.id))
    await assign(db, caller, await make_role(db, rights), Node.post(live.id))
    await _archive_post(db, under)
    await _archive_post(db, direct)
    h = headers(caller)
    url = V1.path(ObservationRoutes.LIST_ALL)
    with_archived = {"include_deleted": True}
    assert _list_ids(await client.get(url, params={**with_archived, "post_ids": [under.id]}, headers=h)) == \
        sorted([observations[under.id], archived_one.id])
    assert _list_ids(await client.get(url, params={"post_ids": [under.id]}, headers=h)) == [observations[under.id]]
    _refused(await client.get(url, params={**with_archived, "post_ids": [direct.id]}, headers=h), "post_ids")
    own = _list_ids(await client.get(url, params={**with_archived, "post_ids": [live.id]}, headers=h))
    mixed = await client.get(url, params={**with_archived, "post_ids": [direct.id, live.id]}, headers=h)
    assert _list_ids(mixed) == own == [observations[live.id]]


async def test_unit_post_lists_drop_mixed_unit_ids(client, db, headers):
    """corps_ids / brigade_ids on the posts of a corps or a brigade: allowed + foreign + unknown equals allowed only"""
    s = await _scene(db)
    await assign(db, s["caller"], await make_role(db, [P.SCOPE_GROUP_VIEW]), Node.group(s["corps_a"].id))
    h = headers(s["caller"])
    for path in (V1.path(CorpsRoutes.CORPS_POSTS, corps_id=s["corps_a"].id),
                 V1.path(BrigadeRoutes.BRIGADE_POSTS, brigade_id=s["brigade_a"].id)):
        for field, own, foreign in (("corps_ids", "corps_a", "corps_b"), ("brigade_ids", "brigade_a", "brigade_b")):
            allowed = _list_ids(await client.get(path, params={field: [s[own].id]}, headers=h))
            assert allowed == [s["a"].id], (path, field)
            mixed = await client.get(path, params={field: [s[foreign].id, s[own].id, UNKNOWN]}, headers=h)
            assert _list_ids(mixed) == allowed, (path, field)


async def test_report_audit_counts_the_dropped_ids(client, db, headers):
    """dropped_count: the ids the scope rule dropped, every field together; absent when nothing was dropped"""
    s = await _scene(db)
    h = headers(s["caller"])
    body = {"report_type": "all_fields", "placement": "current"}
    assert (await client.post(REPORT, json={**body, "post_ids": [s["a"].id]}, headers=h)).status_code == 200
    assert (await client.post(REPORT, json={**body, "post_ids": [s["a"].id, s["b"].id, UNKNOWN, s["b"].id],
                                            "corps_ids": [s["corps_a"].id, s["corps_b"].id]},
                              headers=h)).status_code == 200
    clean, dropped = await _report_rows(db)
    assert "dropped_count" not in clean.params
    assert dropped.params["dropped_count"] == 3
    assert dropped.new_values["filters"]["post_ids"] == [s["a"].id]


async def test_search_audit_row_keeps_the_asked_ids(client, db, headers):
    """A search audit row records the request as asked (system-wide rows, audit.view only), dropped ids included"""
    s = await _scene(db)
    h = headers(s["caller"])
    asked = [s["a"].id, s["b"].id, UNKNOWN]
    response = await client.get(V1.path(SearchRoutes.OBSERVATIONS), params={"post_ids": asked}, headers=h)
    assert _list_ids(response) == [s["observations"][s["a"].id]]
    row = (await db.exec(select(AuditLog).where(col(AuditLog.event) == AuditEvent.SEARCH_OBSERVATIONS.code)
                         .execution_options(populate_existing=True))).one()
    assert row.new_values["params"]["post_ids"] == asked
