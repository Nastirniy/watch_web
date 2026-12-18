"""A media file by id answers as an observation by id does (owner, 2026-12-10, in place of the one 404 of
2026-12-09): an unknown id is 404 media_not_found; an existing media where media.view is not in effect for the caller
is the 403 of the observation routes (post_access_denied with the post_id, no_post_assigned), whatever the state of
the row and whatever the request headers; the state (archived media, archived observation) is told only after the
403 checks. Every route that takes a media id, both transports of the originals."""
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.enums.routes import MediaRoutes, ObservationRoutes
from app.backend.models.audit import AuditLog
from tests.helpers import give, make_dictionary, make_group, make_media, make_observation, make_post, make_user

pytestmark = [pytest.mark.asyncio, pytest.mark.fit_types]

UNKNOWN_ID = 987654321
HELD = ["media.view", "media.create", "media.update", "media.archive"]
# (name, method, route, request extras)
CALLS = [
    ("info", "GET", MediaRoutes.MEDIA_INFO, {}),
    ("download", "GET", MediaRoutes.MEDIA_DOWNLOAD, {}),
    ("download_range", "GET", MediaRoutes.MEDIA_DOWNLOAD, {"headers": {"Range": "bytes=0-1"}}),
    ("download_if_none_match_any", "GET", MediaRoutes.MEDIA_DOWNLOAD, {"headers": {"If-None-Match": "*"}}),
    ("stream", "GET", MediaRoutes.MEDIA_STREAM, {}),
    ("stream_range", "GET", MediaRoutes.MEDIA_STREAM, {"headers": {"Range": "bytes=0-1"}}),
    ("stream_if_none_match_any", "GET", MediaRoutes.MEDIA_STREAM, {"headers": {"If-None-Match": "*"}}),
    ("stream_if_none_match_etag", "GET", MediaRoutes.MEDIA_STREAM, {"etag": True}),
    ("thumbnail", "GET", MediaRoutes.MEDIA_THUMBNAIL, {}),
    ("storyboard", "GET", MediaRoutes.MEDIA_STORYBOARD, {}),
    ("share", "POST", MediaRoutes.MEDIA_SHARE, {"json": {}}),
    ("regenerate", "POST", MediaRoutes.MEDIA_THUMBNAIL_REGENERATE, {}),
    ("archive", "POST", MediaRoutes.MEDIA_ARCHIVE, {}),
    ("restore", "POST", MediaRoutes.MEDIA_RESTORE, {}),
]
CALL_IDS = [call[0] for call in CALLS]
READ_IDS = [name for name, method, route, _ in CALLS if method == "GET" or route is MediaRoutes.MEDIA_SHARE]
READ_CALLS = [call for call in CALLS if call[0] in READ_IDS]
# What the uploader with HELD at the post gets for a live image on disk: (behind nginx, direct), each the status
# and, for a problem, its code. Never the 403 or the 404 of a caller without access.
OWN = {
    "info": ((200, None), (200, None)),
    "download": ((200, None), (200, None)),
    "download_range": ((200, None), (206, None)),       # behind nginx the range is nginx's (X-Accel-Redirect)
    "download_if_none_match_any": ((304, None), (304, None)),
    "stream": ((200, None), (200, None)),
    "stream_range": ((200, None), (206, None)),
    "stream_if_none_match_any": ((304, None), (304, None)),
    "stream_if_none_match_etag": ((304, None), (304, None)),
    "thumbnail": ((200, None), (None, None)),       # direct: the API asks the renderer, which no test runs
    "storyboard": ((422, "storyboard_unsupported"), (422, "storyboard_unsupported")),      # an image
    "share": ((200, None), (200, None)),
    "regenerate": ((200, None), (200, None)),
    "archive": ((200, None), (200, None)),
    "restore": ((409, "media_not_archived"), (409, "media_not_archived")),
}
PROBLEM_MEMBERS = {"type", "title", "status", "detail", "instance", "code"}
ACCESS_MEMBERS = PROBLEM_MEMBERS | {"required", "missing"}


@pytest.fixture(params=[True, False], ids=["nginx", "direct"])
def storage(request, tmp_path, monkeypatch):
    """Both transports of the originals: X-Accel-Redirect behind nginx (the stream auth route too) and the API's own"""
    monkeypatch.setattr(settings.storage, "upload_path", str(tmp_path))
    monkeypatch.setattr(settings.storage, "enable_nginx", request.param)
    return tmp_path


def _on_disk(storage, media):
    """The file exists: nothing about it decides an access answer"""
    path = storage / media.file_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"original")


async def _ask(client, headers, caller, call, media_id, media=None):
    _, method, route, extras = call
    sent = dict(headers(caller))
    sent.update(extras.get("headers", {}))
    if extras.get("etag"):
        # the real ETag of the file when there is one: a guess that hits must not answer 304 to a refused caller
        sent["If-None-Match"] = f'"{media.file_hash}"' if media is not None else f'"{"0" * 64}"'
    return await client.request(method, V1.path(route, media_id=media_id), headers=sent, json=extras.get("json"))


def _is(response, status, code):
    """A problem with this status and code, and nothing of the file in its headers"""
    assert response.status_code == status, response.text
    assert response.json()["code"] == code, response.text
    for name in ("etag", "repr-digest", "x-accel-redirect", "x-file-hash"):
        assert name not in response.headers, (name, response.text)
    return response.json()


def _is_post_access_denied(response, post_id):
    """The 403 check_post answers for a view permission, the one of the observation routes: the post named"""
    body = _is(response, 403, "post_access_denied")
    assert set(body) == ACCESS_MEMBERS | {"post_id", "resource_type"}, body
    assert (body["post_id"], body["resource_type"], body["missing"]) == (post_id, "media", ["media.view"]), body
    return body


def _without_instance(body):
    return {name: value for name, value in body.items() if name != "instance"}


async def _foreign_scene(db):
    """A media at post A; a caller holding every media permission at post B only"""
    post_a, post_b = await make_post(db), await make_post(db)
    ids = await make_dictionary(db)
    owner = await make_user(db, perms=["media.view"], post_id=post_a.id)
    observation = await make_observation(db, owner, post_a, ids["signal_type_id"])
    caller = await make_user(db, post_id=post_b.id)
    await give(db, caller, HELD, Node.post(post_b.id))
    return post_a, post_b, owner, observation, caller


async def _own_scene(db, at_post, elsewhere=()):
    """A caller holding at_post at their post (and elsewhere at another post), with an observation of their own"""
    post, other = await make_post(db), await make_post(db)
    ids = await make_dictionary(db)
    caller = await make_user(db, post_id=post.id)
    await give(db, caller, at_post, Node.post(post.id))
    if elsewhere:
        await give(db, caller, elsewhere, Node.post(other.id))
    observation = await make_observation(db, caller, post, ids["signal_type_id"])
    return post, caller, observation


async def _archive(db, row):
    row.is_deleted = True
    db.add(row)
    await db.commit()


async def _without_observation(db, media):
    media.observation_id = None
    db.add(media)
    await db.commit()


# ------------------------------------------------------------------------------------ unknown, foreign, own

@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_an_unknown_id_is_media_not_found(client, db, headers, storage, call):
    _, caller, _ = await _own_scene(db, HELD)
    body = _is(await _ask(client, headers, caller, call, UNKNOWN_ID), 404, "media_not_found")
    assert set(body) == PROBLEM_MEMBERS, body


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize("media_type", ["image", "video"])
async def test_a_media_of_another_post_is_post_access_denied(client, db, headers, storage, call, media_type):
    """The answer of stage 1e was 404 media_not_found, as an unknown id"""
    post_a, _, owner, observation, caller = await _foreign_scene(db)
    media = await make_media(db, observation, owner, media_type=media_type)
    _on_disk(storage, media)
    _is_post_access_denied(await _ask(client, headers, caller, call, media.id, media), post_a.id)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize("archived", ["media", "observation"])
async def test_an_outsider_gets_the_same_403_whatever_the_state(client, db, headers, storage, call, archived):
    """Scope before state, as the observation routes: an archived media or a media of an archived observation at
    another post answers what a live one does"""
    post_a, _, owner, observation, caller = await _foreign_scene(db)
    live = await make_media(db, observation, owner)
    other = await make_observation(db, owner, post_a, observation.signal_type_id)
    media = await make_media(db, other, owner, is_deleted=archived == "media")
    if archived == "observation":
        await _archive(db, other)
    for row in (live, media):
        _on_disk(storage, row)

    refused = _is_post_access_denied(await _ask(client, headers, caller, call, media.id, media), post_a.id)
    same = _is_post_access_denied(await _ask(client, headers, caller, call, live.id, live), post_a.id)
    assert _without_instance(refused) == _without_instance(same)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_a_grant_at_an_archived_post_gives_no_access_to_its_media(client, db, headers, storage, call):
    """media.view held at the archived post of the media (it counts nowhere) and in effect at another post"""
    post_a, _, owner, observation, caller = await _foreign_scene(db)
    await give(db, caller, HELD, Node.post(post_a.id))
    media = await make_media(db, observation, owner)
    _on_disk(storage, media)
    await _archive(db, post_a)
    _is_post_access_denied(await _ask(client, headers, caller, call, media.id, media), post_a.id)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_a_caller_whose_only_grant_is_at_an_archived_post_gets_one_answer(client, db, headers, storage, call):
    """The permissions are held nowhere: require() refuses the caller before any media is looked up"""
    post = await make_post(db)
    ids = await make_dictionary(db)
    caller = await make_user(db, post_id=post.id)
    await give(db, caller, HELD, Node.post(post.id))
    media = await make_media(db, await make_observation(db, caller, post, ids["signal_type_id"]), caller)
    await _archive(db, post)

    existing = _is(await _ask(client, headers, caller, call, media.id, media), 403, "permission_denied")
    unknown = _is(await _ask(client, headers, caller, call, UNKNOWN_ID), 403, "permission_denied")
    assert _without_instance(existing) == _without_instance(unknown)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_permissions_in_effect_at_no_post_are_no_post_assigned(client, db, headers, storage, call):
    """Held at a group without posts: check_post's answer, as on the observation routes"""
    _, _, owner, observation, _ = await _foreign_scene(db)
    caller = await make_user(db)
    await give(db, caller, HELD, Node.group((await make_group(db)).id))
    media = await make_media(db, observation, owner)
    _on_disk(storage, media)
    body = _is(await _ask(client, headers, caller, call, media.id, media), 403, "no_post_assigned")
    assert set(body) == ACCESS_MEMBERS and body["missing"] == ["media.view"], body
    _is(await _ask(client, headers, caller, call, UNKNOWN_ID), 404, "media_not_found")


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_the_uploader_at_the_post_is_answered(client, db, headers, storage, call):
    _, caller, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, caller)
    _on_disk(storage, media)

    answer = await _ask(client, headers, caller, call, media.id, media)
    status, code = OWN[call[0]][0 if settings.storage.enable_nginx else 1]
    assert answer.status_code not in (401, 403, 404), answer.text
    assert status is None or answer.status_code == status, answer.text
    if code is not None:
        assert answer.json()["code"] == code, answer.text


async def test_a_viewer_of_the_post_reads_the_media(client, db, headers):
    _, caller, observation = await _own_scene(db, ["media.view"])
    media = await make_media(db, observation, caller)
    shown = await client.get(V1.path(MediaRoutes.MEDIA_INFO, media_id=media.id), headers=headers(caller))
    assert shown.status_code == 200, shown.text
    assert shown.json()["id"] == media.id


async def test_a_grant_at_a_group_above_an_archived_post_still_reads_its_media(client, db, headers):
    """Only a grant at the archived post itself stops applying; one inherited from its group keeps showing the media"""
    group = await make_group(db)
    post = await make_post(db, group_id=group.id)
    ids = await make_dictionary(db)
    owner = await make_user(db, perms=["media.view"], post_id=post.id)
    media = await make_media(db, await make_observation(db, owner, post, ids["signal_type_id"]), owner)
    caller = await make_user(db)
    await give(db, caller, ["media.view"], Node.group(group.id))
    await _archive(db, post)

    shown = await client.get(V1.path(MediaRoutes.MEDIA_INFO, media_id=media.id), headers=headers(caller))
    assert shown.status_code == 200, shown.text


# --------------------------------------------------------------------------- the same answer as an observation

def _unified(body, resource):
    """A 403 body with what names the resource taken out: resource_type and the prefix of the permission"""
    assert body.get("resource_type", resource) == resource, body
    kept = {name: value for name, value in body.items() if name not in ("instance", "resource_type")}
    return repr(kept).replace(f"{resource}.", "X.").replace(f"view {resource} data", "view X data")


async def _same_refusal(client, headers, caller, media, observation):
    """The media route and the observation route, a read and a write, for one caller and one post: the same 403"""
    pairs = [
        (await client.get(V1.path(MediaRoutes.MEDIA_INFO, media_id=media.id), headers=headers(caller)),
         await client.get(V1.path(ObservationRoutes.OBSERVATION_FREQUENCIES, observation_id=observation.id),
                          headers=headers(caller))),
        (await client.post(V1.path(MediaRoutes.MEDIA_ARCHIVE, media_id=media.id), headers=headers(caller)),
         await client.post(V1.path(ObservationRoutes.OBSERVATION_ARCHIVE, observation_id=observation.id),
                           headers=headers(caller))),
    ]
    for of_media, of_observation in pairs:
        assert of_media.status_code == of_observation.status_code == 403, (of_media.text, of_observation.text)
        assert set(of_media.json()) == set(of_observation.json())
        assert _unified(of_media.json(), "media") == _unified(of_observation.json(), "observation")
    return pairs[0][0].json(), pairs[0][1].json()


async def test_a_foreign_media_and_a_foreign_observation_answer_the_same_403(client, db, headers):
    """Same code, same members, same post_id; only the resource named differs (resource_type, the view permission)"""
    post_a, post_b, owner, observation, caller = await _foreign_scene(db)
    await give(db, caller, ["observation.view", "observation.archive"], Node.post(post_b.id))
    media = await make_media(db, observation, owner)

    of_media, of_observation = await _same_refusal(client, headers, caller, media, observation)
    assert of_media["code"] == of_observation["code"] == "post_access_denied"
    assert of_media["post_id"] == of_observation["post_id"] == post_a.id
    assert (of_media["resource_type"], of_observation["resource_type"]) == ("media", "observation")
    assert (of_media["missing"], of_observation["missing"]) == (["media.view"], ["observation.view"])


async def test_no_post_at_all_answers_the_same_403_for_a_media_and_an_observation(client, db, headers):
    _, _, owner, observation, _ = await _foreign_scene(db)
    caller = await make_user(db)
    await give(db, caller, [*HELD, "observation.view", "observation.archive"], Node.group((await make_group(db)).id))
    media = await make_media(db, observation, owner)

    of_media, of_observation = await _same_refusal(client, headers, caller, media, observation)
    assert of_media["code"] == of_observation["code"] == "no_post_assigned"


async def test_unknown_ids_answer_404_for_a_media_and_an_observation(client, db, headers):
    _, _, _, _, caller = await _foreign_scene(db)
    await give(db, caller, ["observation.view"], ROOT)
    of_media = await client.get(V1.path(MediaRoutes.MEDIA_INFO, media_id=UNKNOWN_ID), headers=headers(caller))
    of_observation = await client.get(V1.path(ObservationRoutes.OBSERVATION_FREQUENCIES, observation_id=UNKNOWN_ID),
                                      headers=headers(caller))
    assert (of_media.status_code, of_media.json()["code"]) == (404, "media_not_found")
    assert (of_observation.status_code, of_observation.json()["code"]) == (404, "observation_not_found")
    assert set(of_media.json()) == set(of_observation.json())


# ------------------------------------------------------------------- the write permission, after media.view

@pytest.mark.parametrize("route", [MediaRoutes.MEDIA_ARCHIVE, MediaRoutes.MEDIA_RESTORE,
                                   MediaRoutes.MEDIA_THUMBNAIL_REGENERATE])
@pytest.mark.parametrize("archived", [False, True])
async def test_a_viewer_without_the_write_permission_at_the_post_is_told_so(client, db, headers, route, archived):
    """403 post_write_denied, the post named, whatever the state of the row (as the observation routes)"""
    post, caller, observation = await _own_scene(db, ["media.view"], elsewhere=HELD)
    media = await make_media(db, observation, caller, media_type="video", is_deleted=archived)

    refused = await client.post(V1.path(route, media_id=media.id), headers=headers(caller))
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "post_write_denied"
    assert refused.json()["post_id"] == post.id


async def _share_rows(db):
    rows = await db.exec(select(AuditLog.id).where(col(AuditLog.event) == AuditEvent.MEDIA_SHARE.code))
    return len(rows.all())


async def test_share_without_media_create_at_the_post_is_post_write_denied(client, db, headers):
    """A public link is handed out only by a caller who may add media at the post (owner, 2026-12-15): 403
    post_write_denied naming the post, also when media.create is held at another post, and no audit row"""
    post, caller, observation = await _own_scene(db, ["media.view"], elsewhere=["media.create"])
    media = await make_media(db, observation, caller)
    before = await _share_rows(db)

    refused = await client.post(V1.path(MediaRoutes.MEDIA_SHARE, media_id=media.id), json={}, headers=headers(caller))
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "post_write_denied"
    assert refused.json()["post_id"] == post.id
    assert await _share_rows(db) == before


async def test_share_of_media_without_an_observation_needs_media_create_at_the_root(client, db, headers):
    _, owner, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, owner)
    await _without_observation(db, media)
    caller = await make_user(db)
    await give(db, caller, ["media.view"], ROOT)
    await give(db, caller, ["media.create"], Node.post((await make_post(db)).id))    # held somewhere, not at the root

    refused = await client.post(V1.path(MediaRoutes.MEDIA_SHARE, media_id=media.id), json={}, headers=headers(caller))
    assert (refused.status_code, refused.json()["code"]) == (403, "permission_required_for_action"), refused.text
    assert (refused.json()["permission"], refused.json()["action"]) == ("media.create", "share_media")


# --------------------------------------------------------------------------------- the state, after the 403s

@pytest.mark.parametrize("call", READ_CALLS, ids=READ_IDS)
async def test_an_archived_media_is_media_not_found_on_the_reads(client, db, headers, storage, call):
    """For everyone at the post, media.archive or not: the reads never show an archived media"""
    _, caller, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, caller, is_deleted=True)
    _on_disk(storage, media)
    _is(await _ask(client, headers, caller, call, media.id, media), 404, "media_not_found")


async def test_regenerate_of_an_archived_media_needs_media_archive_at_its_post(client, db, headers, storage):
    """Kept from stage 1e: an archived row is acted on only where media.archive is in effect (regenerate acted on
    it with media.update alone); for anyone else at the post it is not there, as on the reads"""
    _, caller, observation = await _own_scene(db, ["media.view", "media.update"], elsewhere=HELD)
    media = await make_media(db, observation, caller, media_type="video", is_deleted=True, poster_status="ready")
    url = V1.path(MediaRoutes.MEDIA_THUMBNAIL_REGENERATE, media_id=media.id)

    _is(await client.post(url, headers=headers(caller)), 404, "media_not_found")
    await db.refresh(media)
    assert media.poster_status == "ready"

    await give(db, caller, ["media.archive"], Node.post(observation.post_id))
    queued = await client.post(url, headers=headers(caller))
    assert queued.status_code == 200, queued.text


async def test_media_archive_at_the_post_restores_an_archived_media(client, db, headers):
    _, caller, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, caller, is_deleted=True)

    again = await client.post(V1.path(MediaRoutes.MEDIA_ARCHIVE, media_id=media.id), headers=headers(caller))
    assert (again.status_code, again.json()["code"]) == (404, "media_not_found")
    hidden = await client.get(V1.path(MediaRoutes.MEDIA_INFO, media_id=media.id), headers=headers(caller))
    assert (hidden.status_code, hidden.json()["code"]) == (404, "media_not_found")
    restored = await client.post(V1.path(MediaRoutes.MEDIA_RESTORE, media_id=media.id), headers=headers(caller))
    assert restored.status_code == 200, restored.text
    live = await client.post(V1.path(MediaRoutes.MEDIA_RESTORE, media_id=media.id), headers=headers(caller))
    assert (live.status_code, live.json()["code"]) == (409, "media_not_archived")


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize("observation_perms", [[], ["observation.archive"], ["observation.view"]],
                         ids=["none", "archive_only", "view_only"])
async def test_a_media_of_an_archived_observation_is_media_not_found_without_the_archive_rights(
        client, db, headers, storage, call, observation_perms):
    """Kept from stage 1e: an archived observation is not there for a caller who does not see archived observations
    (the observation lists show them to observation.view and observation.archive together), so its media is not
    either; media_observation_not_found would say that the observation exists and is archived"""
    _, caller, observation = await _own_scene(db, [*HELD, *observation_perms])
    media = await make_media(db, observation, caller)
    _on_disk(storage, media)
    await _archive(db, observation)
    _is(await _ask(client, headers, caller, call, media.id, media), 404, "media_not_found")


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_observation_archive_at_the_post_keeps_media_observation_not_found(client, db, headers, storage, call):
    """A caller who sees archived observations at the post is told what is archived"""
    _, caller, observation = await _own_scene(db, [*HELD, "observation.view", "observation.archive"])
    media = await make_media(db, observation, caller)
    _on_disk(storage, media)
    await _archive(db, observation)
    _is(await _ask(client, headers, caller, call, media.id, media), 404, "media_observation_not_found")


# ------------------------------------------------------------------ old data: a media without an observation

@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_a_media_without_an_observation_needs_media_view_at_the_root(client, db, headers, storage, call):
    """It has no post: its node is the root, and the 403 is the one of a permission needed at a node
    (permission_required_for_action), as media.update and media.archive of such a media already answer"""
    _, caller, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, caller)
    await _without_observation(db, media)
    _on_disk(storage, media)

    body = _is(await _ask(client, headers, caller, call, media.id, media), 403, "permission_required_for_action")
    assert (body["permission"], body["action"], body["missing"]) == ("media.view", "view_media", ["media.view"]), body


@pytest.mark.parametrize("call", READ_CALLS, ids=READ_IDS)
async def test_media_view_at_the_root_keeps_the_answer_for_media_without_an_observation(client, db, headers, storage,
                                                                                       call):
    _, owner, observation = await _own_scene(db, ["media.view"])
    media = await make_media(db, observation, owner)
    await _without_observation(db, media)
    _on_disk(storage, media)
    caller = await make_user(db)
    # share is a public link: media.create besides media.view (owner, 2026-12-15)
    await give(db, caller, ["media.view", "media.create"], ROOT)
    _is(await _ask(client, headers, caller, call, media.id, media), 404, "media_observation_not_found")


async def test_archive_and_restore_of_media_without_an_observation_need_media_archive_at_the_root(client, db,
                                                                                                headers):
    """Kept from stage 1e (M1): archive checked media.archive nowhere for old data without an observation, restore
    needed it at the root, so an uploader could archive what they could then not restore"""
    _, caller, observation = await _own_scene(db, ["media.archive"])
    await give(db, caller, ["media.view"], ROOT)
    media = await make_media(db, observation, caller)
    await _without_observation(db, media)

    archive = V1.path(MediaRoutes.MEDIA_ARCHIVE, media_id=media.id)
    refused = await client.post(archive, headers=headers(caller))
    assert (refused.status_code, refused.json()["code"]) == (403, "permission_required_for_action"), refused.text
    assert (refused.json()["permission"], refused.json()["action"]) == ("media.archive", "archive_media")

    await give(db, caller, ["media.archive"], ROOT)
    archived = await client.post(archive, headers=headers(caller))
    assert archived.status_code == 200, archived.text
    restored = await client.post(V1.path(MediaRoutes.MEDIA_RESTORE, media_id=media.id), headers=headers(caller))
    assert restored.status_code == 200, restored.text


# ------------------------------------------------------- the order after media.view: ownership, the post, the state

async def _colleague_scene(db, observation_perms=()):
    """An uploader's observation at a post, and a colleague there with HELD but without media.manage_any"""
    post, uploader, observation = await _own_scene(db, HELD)
    colleague = await make_user(db, post_id=post.id)
    await give(db, colleague, [*HELD, *observation_perms], Node.post(post.id))
    return post, uploader, colleague, observation


@pytest.mark.parametrize("route", [MediaRoutes.MEDIA_ARCHIVE, MediaRoutes.MEDIA_RESTORE])
@pytest.mark.parametrize("state", ["live", "archived", "observation_archived", "observation_archived_seen"])
async def test_ownership_comes_before_the_state(client, db, headers, route, state):
    """Someone else's file: 403 media_not_owner whatever the row and its observation look like, where the uploader
    gets 404 media_not_found, 409 media_not_archived or 404 media_observation_not_found"""
    seen = ["observation.view", "observation.archive"] if state == "observation_archived_seen" else []
    _, uploader, colleague, observation = await _colleague_scene(db, seen)
    media = await make_media(db, observation, uploader, is_deleted=state == "archived")
    if state.startswith("observation_archived"):
        await _archive(db, observation)

    refused = await client.post(V1.path(route, media_id=media.id), headers=headers(colleague))
    body = _is(refused, 403, "media_not_owner")
    assert body["missing"] == ["media.manage_any"], body


@pytest.mark.parametrize("route", [MediaRoutes.MEDIA_ARCHIVE, MediaRoutes.MEDIA_RESTORE])
@pytest.mark.parametrize("state", ["live", "archived", "observation_archived"])
async def test_an_observation_no_longer_active_comes_before_the_state(client, db, headers, route, state):
    """The uploader's own file of a disappeared observation: 403 observation_not_active before any 404 or 409"""
    _, uploader, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, uploader, is_deleted=state == "archived")
    observation.status = "disappeared"
    observation.is_deleted = state == "observation_archived"
    db.add(observation)
    await db.commit()

    refused = await client.post(V1.path(route, media_id=media.id), headers=headers(uploader))
    body = _is(refused, 403, "observation_not_active")
    assert body["observation_status"] == "disappeared", body


@pytest.mark.parametrize("route", [MediaRoutes.MEDIA_ARCHIVE, MediaRoutes.MEDIA_RESTORE,
                                   MediaRoutes.MEDIA_THUMBNAIL_REGENERATE])
@pytest.mark.parametrize("state", ["live", "archived", "observation_archived"])
async def test_an_archived_post_comes_before_the_state(client, db, headers, storage, route, state):
    """409 post_archived for a caller whose grant (at the group above) still applies, where a live post answers
    404 media_not_found (archive of an archived media), 409 media_not_archived (restore of a live one) or 404
    media_observation_not_found"""
    group = await make_group(db)
    post = await make_post(db, group_id=group.id)
    ids = await make_dictionary(db)
    caller = await make_user(db)
    await give(db, caller, [*HELD, "observation.view", "observation.archive"], Node.group(group.id))
    observation = await make_observation(db, caller, post, ids["signal_type_id"])
    media = await make_media(db, observation, caller, media_type="video", is_deleted=state == "archived")
    if state == "observation_archived":
        await _archive(db, observation)
    await _archive(db, post)

    refused = await client.post(V1.path(route, media_id=media.id), headers=headers(caller))
    body = _is(refused, 409, "post_archived")
    assert body["post_id"] == post.id, body


async def test_regenerate_of_an_archived_media_without_an_observation_needs_media_archive_at_the_root(
        client, db, headers, storage):
    """The node of old data without an observation is the root: media.view and media.update there are not enough
    for an archived row"""
    _, owner, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, owner, media_type="video", is_deleted=True, poster_status="ready")
    await _without_observation(db, media)
    caller = await make_user(db)
    await give(db, caller, ["media.view", "media.update"], ROOT)
    url = V1.path(MediaRoutes.MEDIA_THUMBNAIL_REGENERATE, media_id=media.id)

    _is(await client.post(url, headers=headers(caller)), 404, "media_not_found")
    await db.refresh(media)
    assert media.poster_status == "ready"

    await give(db, caller, ["media.archive"], ROOT)
    queued = await client.post(url, headers=headers(caller))
    assert queued.status_code == 200, queued.text
    await db.refresh(media)
    assert media.poster_status == "pending"


# ------------------------------------------------------------------ the media of an observation, by its id

async def _listed(client, headers, caller, observation_id):
    return await client.post(V1.path(MediaRoutes.LIST_ALL_ATTACHED_MEDIA), json={"observation_id": observation_id},
                             headers=headers(caller))


@pytest.mark.parametrize("archived", [False, True])
async def test_the_media_list_of_a_foreign_observation_is_the_same_403_archived_or_not(client, db, headers, archived):
    """Reproduced: an outsider got 404 observation_not_found for an archived observation and 403 for a live one"""
    post_a, _, owner, observation, caller = await _foreign_scene(db)
    await make_media(db, observation, owner)
    if archived:
        await _archive(db, observation)

    body = _is(await _listed(client, headers, caller, observation.id), 403, "post_access_denied")
    assert (body["post_id"], body["missing"]) == (post_a.id, ["media.view"]), body
    assert body["resource_type"] == "observation media" and set(body) == ACCESS_MEMBERS | {"post_id", "resource_type"}
    _is(await _listed(client, headers, caller, UNKNOWN_ID), 404, "observation_not_found")


async def test_the_media_list_of_an_own_observation(client, db, headers):
    _, caller, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, caller)

    shown = await _listed(client, headers, caller, observation.id)
    assert shown.status_code == 200 and [item["id"] for item in shown.json()] == [media.id], shown.text
    await _archive(db, observation)
    _is(await _listed(client, headers, caller, observation.id), 404, "observation_not_found")
