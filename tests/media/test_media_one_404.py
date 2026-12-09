"""One answer for a media the caller may not view and for an unknown id (owner, 2026-12-09): every route that takes
a media id answers 404 media_not_found with the same body and headers for both, so walking ids tells nothing about
which media exist or at which post. Something more specific (403 for a missing write permission, 409, 202,
media_observation_not_found) comes only after the caller may view the media."""
import pytest

from app.backend.api.v1 import V1
from app.backend.auth.scope import ROOT, Node
from app.backend.config import settings
from app.backend.enums.routes import MediaRoutes
from tests.helpers import give, make_dictionary, make_group, make_media, make_observation, make_post, make_user

pytestmark = [pytest.mark.asyncio, pytest.mark.fit_types]

UNKNOWN_ID = 987654321
HELD = ["media.view", "media.update", "media.archive"]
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
# Headers that differ between any two answers: the request id, and the length of a body naming another path
PER_REQUEST = {"x-request-id", "content-length", "date"}


@pytest.fixture(params=[True, False], ids=["nginx", "direct"])
def storage(request, tmp_path, monkeypatch):
    """Both transports of the originals: X-Accel-Redirect behind nginx (the stream auth route too) and the API's own"""
    monkeypatch.setattr(settings.storage, "upload_path", str(tmp_path))
    monkeypatch.setattr(settings.storage, "enable_nginx", request.param)
    return tmp_path


async def _ask(client, headers, caller, call, media_id, media=None):
    _, method, route, extras = call
    sent = dict(headers(caller))
    sent.update(extras.get("headers", {}))
    if extras.get("etag"):
        # the real ETag of the hidden file when there is one: a guess that hits must not answer 304
        sent["If-None-Match"] = f'"{media.file_hash}"' if media is not None else f'"{"0" * 64}"'
    return await client.request(method, V1.path(route, media_id=media_id), headers=sent, json=extras.get("json"))


def _comparable(response):
    body = dict(response.json())
    body.pop("instance")
    sent = {name: value for name, value in response.headers.items() if name.lower() not in PER_REQUEST}
    return response.status_code, body, sent


async def _assert_looks_unknown(client, headers, caller, call, media, storage):
    """The answer for the hidden media is the answer for an id nobody has: 404 media_not_found, nothing else"""
    path = storage / media.file_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"original")       # on disk: nothing about the file decides the answer
    hidden = await _ask(client, headers, caller, call, media.id, media)
    unknown = await _ask(client, headers, caller, call, UNKNOWN_ID)
    assert unknown.status_code == 404, unknown.text
    assert unknown.json()["code"] == "media_not_found"
    assert _comparable(hidden) == _comparable(unknown), hidden.text
    assert set(hidden.json()) == {"type", "title", "status", "detail", "instance", "code"}, hidden.text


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


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize("media_type", ["image", "video"])
async def test_a_media_of_another_post_answers_as_an_unknown_id(client, db, headers, storage, call, media_type):
    """Reproduced: 403 post_access_denied with the post_id of the media, against 404 for an unknown id"""
    _, _, owner, observation, caller = await _foreign_scene(db)
    media = await make_media(db, observation, owner, media_type=media_type)
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_an_archived_media_of_another_post_answers_as_an_unknown_id(client, db, headers, storage, call):
    """The write routes load archived rows too: the state of a row the caller may not view shows nothing"""
    _, _, owner, observation, caller = await _foreign_scene(db)
    media = await make_media(db, observation, owner, is_deleted=True)
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_a_grant_at_an_archived_post_shows_none_of_its_media(client, db, headers, storage, call):
    """media.view held at the archived post of the media (it counts nowhere) and in effect at another post"""
    post_a, _, owner, observation, caller = await _foreign_scene(db)
    await give(db, caller, HELD, Node.post(post_a.id))
    media = await make_media(db, observation, owner)
    await _archive(db, post_a)
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_a_caller_whose_only_grant_is_at_an_archived_post_gets_one_answer(client, db, headers, storage, call):
    """The permissions are held nowhere: require() refuses the caller before any media is looked up"""
    post = await make_post(db)
    ids = await make_dictionary(db)
    caller = await make_user(db, post_id=post.id)
    await give(db, caller, HELD, Node.post(post.id))
    media = await make_media(db, await make_observation(db, caller, post, ids["signal_type_id"]), caller)
    await _archive(db, post)

    hidden = await _ask(client, headers, caller, call, media.id, media)
    unknown = await _ask(client, headers, caller, call, UNKNOWN_ID)
    assert hidden.status_code == 403, hidden.text
    assert hidden.json()["code"] == "permission_denied"
    assert _comparable(hidden) == _comparable(unknown)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_permissions_in_effect_at_no_post_show_no_media(client, db, headers, storage, call):
    """Held at a group without posts: the answer was 403 no_post_assigned for a media, 404 for an unknown id"""
    _, _, owner, observation, _ = await _foreign_scene(db)
    caller = await make_user(db)
    await give(db, caller, HELD, Node.group((await make_group(db)).id))
    media = await make_media(db, observation, owner)
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_an_archived_media_is_unknown_without_media_archive_at_its_post(client, db, headers, storage, call):
    """media.archive held at another post only: the archive, restore and regenerate routes answered 403
    post_write_denied (or regenerated the poster) for an archived row the lists never show this caller"""
    _, caller, observation = await _own_scene(db, ["media.view", "media.update"], elsewhere=HELD)
    media = await make_media(db, observation, caller, is_deleted=True)
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_a_media_of_an_archived_observation_is_unknown_without_observation_archive(client, db, headers, storage,
                                                                                         call):
    """Reproduced: 404 media_observation_not_found told a caller who cannot see archived observations that the id
    is a media of one"""
    _, caller, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, caller)
    await _archive(db, observation)
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_a_media_without_an_observation_is_unknown_below_the_root(client, db, headers, storage, call):
    """Old data without an observation has no post: only media.view at the root shows it"""
    _, caller, observation = await _own_scene(db, HELD)
    media = await make_media(db, observation, caller)
    media.observation_id = None
    db.add(media)
    await db.commit()
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


# ----------------------------------------------------------------- what a caller who may view the media still gets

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


@pytest.mark.parametrize("route", [MediaRoutes.MEDIA_ARCHIVE, MediaRoutes.MEDIA_THUMBNAIL_REGENERATE])
async def test_a_viewer_without_the_write_permission_at_the_post_is_told_so(client, db, headers, route):
    """After the caller may view the media the specific answer stays: 403 post_write_denied, the post named"""
    post, caller, observation = await _own_scene(db, ["media.view"], elsewhere=HELD)
    media = await make_media(db, observation, caller, media_type="video")

    refused = await client.post(V1.path(route, media_id=media.id), headers=headers(caller))
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "post_write_denied"
    assert refused.json()["post_id"] == post.id


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_observation_archive_at_the_post_keeps_media_observation_not_found(client, db, headers, storage, call):
    """A caller who sees archived observations at the post keeps the answer every route gave before"""
    _, caller, observation = await _own_scene(db, [*HELD, "observation.view", "observation.archive"])
    media = await make_media(db, observation, caller)
    await _archive(db, observation)

    answer = await _ask(client, headers, caller, call, media.id, media)
    assert answer.status_code == 404, answer.text
    assert answer.json()["code"] == "media_observation_not_found"


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_observation_archive_without_observation_view_shows_no_archived_observation(client, db, headers,
                                                                                         storage, call):
    """The observation lists show archived rows to observation.view and observation.archive together: archive alone
    does not tell that the media's observation is archived"""
    _, caller, observation = await _own_scene(db, [*HELD, "observation.archive"])
    media = await make_media(db, observation, caller)
    await _archive(db, observation)
    await _assert_looks_unknown(client, headers, caller, call, media, storage)


async def test_archive_and_restore_of_media_without_an_observation_need_media_archive_at_the_root(client, db,
                                                                                                headers):
    """Reproduced: archive checked media.archive nowhere for old data without an observation, restore needed it at
    the root, so an uploader could archive what they could then not restore"""
    _, caller, observation = await _own_scene(db, ["media.archive"])
    await give(db, caller, ["media.view"], ROOT)
    media = await make_media(db, observation, caller)
    media.observation_id = None
    db.add(media)
    await db.commit()

    archive = V1.path(MediaRoutes.MEDIA_ARCHIVE, media_id=media.id)
    refused = await client.post(archive, headers=headers(caller))
    assert (refused.status_code, refused.json()["code"]) == (403, "permission_required_for_action"), refused.text

    await give(db, caller, ["media.archive"], ROOT)
    archived = await client.post(archive, headers=headers(caller))
    assert archived.status_code == 200, archived.text
    restored = await client.post(V1.path(MediaRoutes.MEDIA_RESTORE, media_id=media.id), headers=headers(caller))
    assert restored.status_code == 200, restored.text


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


@pytest.mark.parametrize("call", [call for call in CALLS if call[0] in READ_IDS], ids=READ_IDS)
async def test_media_view_at_the_root_keeps_the_answer_for_media_without_an_observation(client, db, headers, storage,
                                                                                       call):
    _, owner, observation = await _own_scene(db, ["media.view"])
    media = await make_media(db, observation, owner)
    media.observation_id = None
    db.add(media)
    await db.commit()
    caller = await make_user(db)
    await give(db, caller, ["media.view"], ROOT)

    answer = await _ask(client, headers, caller, call, media.id, media)
    assert answer.status_code == 404, answer.text
    assert answer.json()["code"] == "media_observation_not_found"
