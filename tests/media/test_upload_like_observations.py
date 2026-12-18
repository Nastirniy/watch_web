"""An upload to an observation (POST /media/upload, /media/nginx-upload, POST /media/uploads) answers in the order
of the observation routes (owner, 2026-12-10): an unknown observation is 404 observation_not_found; then the scope,
archived or not (media.view, then media.create at its post: the 403 of check_post); then 409 post_archived; only
then the archived observation, 404 observation_not_found. Nothing is stored or opened by a refused request."""
import pytest
from sqlmodel import select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.errors import ErrorCode
from app.backend.enums.routes import MediaRoutes
from app.backend.errors.coded import CodedError
from app.backend.models.media import MediaFile
from app.backend.models.upload_session import UploadSession
from app.backend.services.media.manager import MediaManager
from tests.helpers import give, make_dictionary, make_group, make_observation, make_post, make_user
from tests.media_helpers import CREATE, make_create_body, make_nginx_temp_file, make_png, post_nginx_upload

pytestmark = [pytest.mark.asyncio, pytest.mark.fit_types]

UNKNOWN_ID = 987654321
HELD = ["media.view", "media.create"]
ROUTES = ["upload", "nginx_upload", "session"]


class _Observation:
    def __init__(self, observation_id):
        self.id = observation_id


async def _upload(route, client, headers, caller, observation_id, temp_dir):
    data = make_png()
    if route == "upload":
        return await client.post(V1.path(MediaRoutes.UPLOAD), headers=headers(caller),
                                 data={"observation_id": observation_id, "media_type": "image"},
                                 files={"file": ("photo.png", data, "image/png")})
    if route == "nginx_upload":
        return await post_nginx_upload(client, headers, caller, _Observation(observation_id),
                                       make_nginx_temp_file(temp_dir, data=data))
    return await client.post(CREATE, json=make_create_body(observation_id, data), headers=headers(caller))


async def _scene(db, group=None):
    post = await make_post(db, **({"group_id": group.id} if group is not None else {}))
    ids = await make_dictionary(db)
    owner = await make_user(db, post_id=post.id)
    await give(db, owner, HELD, Node.post(post.id))
    return post, owner, await make_observation(db, owner, post, ids["signal_type_id"])


async def _archive(db, row):
    row.is_deleted = True
    db.add(row)
    await db.commit()


def _is(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code, response.text
    return response.json()


async def _nothing_written(db):
    assert (await db.exec(select(MediaFile))).all() == []
    assert (await db.exec(select(UploadSession))).all() == []


@pytest.mark.parametrize("route", ROUTES)
async def test_an_unknown_observation_is_observation_not_found(client, db, headers, storage, temp_dir, route):
    _, owner, _ = await _scene(db)
    _is(await _upload(route, client, headers, owner, UNKNOWN_ID, temp_dir), 404, "observation_not_found")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("archived", [False, True])
async def test_an_outsider_gets_the_same_403_archived_or_not(client, db, headers, storage, temp_dir, route, archived):
    """Reproduced: an outsider got 404 observation_not_found for an archived observation, 403 for a live one"""
    post, _, observation = await _scene(db)
    other = await make_post(db)
    outsider = await make_user(db, post_id=other.id)
    await give(db, outsider, HELD, Node.post(other.id))
    if archived:
        await _archive(db, observation)

    body = _is(await _upload(route, client, headers, outsider, observation.id, temp_dir), 403, "post_access_denied")
    assert (body["post_id"], body["resource_type"], body["missing"]) == (post.id, "media", ["media.view"]), body
    await _nothing_written(db)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("archived", [False, True])
async def test_a_viewer_without_media_create_at_the_post_is_told_so_archived_or_not(client, db, headers, storage,
                                                                                    temp_dir, route, archived):
    post, _, observation = await _scene(db)
    other = await make_post(db)
    viewer = await make_user(db, post_id=post.id)
    await give(db, viewer, ["media.view"], Node.post(post.id))
    await give(db, viewer, HELD, Node.post(other.id))
    if archived:
        await _archive(db, observation)

    body = _is(await _upload(route, client, headers, viewer, observation.id, temp_dir), 403, "post_write_denied")
    assert (body["post_id"], body["missing"]) == (post.id, ["media.create"]), body
    await _nothing_written(db)


@pytest.mark.parametrize("route", ROUTES)
async def test_an_archived_observation_is_observation_not_found_for_a_caller_of_the_post(client, db, headers, storage,
                                                                                         temp_dir, route):
    _, owner, observation = await _scene(db)
    await _archive(db, observation)
    _is(await _upload(route, client, headers, owner, observation.id, temp_dir), 404, "observation_not_found")
    await _nothing_written(db)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("archived", [False, True])
async def test_an_archived_post_comes_before_the_archived_observation(client, db, headers, storage, temp_dir, route,
                                                                      archived):
    """409 post_archived for a caller whose grant (at the group above) still applies, as the observation writes"""
    group = await make_group(db)
    post, _, observation = await _scene(db, group)
    caller = await make_user(db)
    await give(db, caller, HELD, Node.group(group.id))
    if archived:
        await _archive(db, observation)
    await _archive(db, post)

    body = _is(await _upload(route, client, headers, caller, observation.id, temp_dir), 409, "post_archived")
    assert body["post_id"] == post.id, body
    await _nothing_written(db)


@pytest.mark.parametrize("route", ROUTES)
async def test_the_owner_uploads(client, db, headers, storage, temp_dir, route):
    _, owner, observation = await _scene(db)
    answer = await _upload(route, client, headers, owner, observation.id, temp_dir)
    assert answer.status_code in (200, 201), answer.text


@pytest.mark.parametrize("route", ROUTES)
async def test_permissions_in_effect_at_no_post_are_no_post_assigned(client, db, headers, storage, temp_dir, route):
    """Held at a group without posts: check_post's answer, as on the observation routes; an unknown id stays 404"""
    _, _, observation = await _scene(db)
    caller = await make_user(db)
    await give(db, caller, HELD, Node.group((await make_group(db)).id))

    body = _is(await _upload(route, client, headers, caller, observation.id, temp_dir), 403, "no_post_assigned")
    assert body["missing"] == ["media.view"], body
    _is(await _upload(route, client, headers, caller, UNKNOWN_ID, temp_dir), 404, "observation_not_found")
    await _nothing_written(db)


async def _archived_under_a_group(db):
    """An observation and its post both archived, rows written directly (no archive route ran: nothing cancelled),
    and a caller whose grant at the group above still applies"""
    group = await make_group(db)
    post, _, observation = await _scene(db, group)
    caller = await make_user(db)
    await give(db, caller, HELD, Node.group(group.id))
    return post, observation, caller


async def test_complete_answers_the_archived_post_before_the_archived_observation(client, db, headers, storage):
    """A session whose observation and post were both archived without its cancel: 409 post_archived, as the create
    and the observation writes (it answered 404 observation_not_found)"""
    post, observation, caller = await _archived_under_a_group(db)
    data = make_png()
    upload_id = (await client.post(CREATE, json=make_create_body(observation.id, data), headers=headers(caller))).json()["id"]
    sent = await client.patch(V1.path(MediaRoutes.UPLOAD_SESSION, upload_id=upload_id), content=data,
                              headers={"Content-Type": "application/offset+octet-stream", "Upload-Offset": "0",
                                       **headers(caller)})
    assert sent.status_code == 204, sent.text
    await _archive(db, observation)
    await _archive(db, post)

    complete = V1.path(MediaRoutes.UPLOAD_SESSION_COMPLETE, upload_id=upload_id)
    body = _is(await client.post(complete, headers=headers(caller)), 409, "post_archived")
    assert body["post_id"] == post.id, body
    assert (await db.exec(select(MediaFile))).all() == []
    assert [row.status for row in (await db.exec(select(UploadSession))).all()] == ["open"]


async def test_the_store_transaction_answers_the_archived_post_before_the_archived_observation(db):
    """The checks of the insert itself, on the locked rows (MediaManager._lock_parents), in the order of the early
    refusal: no observation, the archived post, the archived observation"""
    post, observation, _ = await _archived_under_a_group(db)
    observation_id = observation.id

    with pytest.raises(CodedError) as unknown:
        await MediaManager._lock_parents(db, UNKNOWN_ID)
    assert unknown.value.code is ErrorCode.OBSERVATION_NOT_FOUND
    await db.rollback()

    await _archive(db, observation)
    with pytest.raises(CodedError) as archived:
        await MediaManager._lock_parents(db, observation_id)
    assert archived.value.code is ErrorCode.OBSERVATION_NOT_FOUND
    await db.rollback()

    await _archive(db, post)
    with pytest.raises(CodedError) as both:
        await MediaManager._lock_parents(db, observation_id)
    assert both.value.code is ErrorCode.POST_ARCHIVED and both.value.params == {"post_id": post.id}
    await db.rollback()
