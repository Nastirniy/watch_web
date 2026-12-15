"""Filters of the media list and the media search (GET /media, GET /search/media): the plurals observation_ids,
post_ids, user_ids, corps_ids, brigade_ids (any of; the singles are not filters: 422 extra_forbidden), duration_from / duration_to,
video_codec, audio_codec, thumbnail_status (the SQL rule agrees with MediaFile.thumbnail_status), file_hash and the
duration_seconds sort."""
import pytest

from app.backend.api.v1 import V1
from app.backend.config import settings
from app.backend.enums.general import ThumbnailStatus
from app.backend.enums.routes import MediaRoutes, ObservationRoutes, SearchRoutes
from app.backend.models.observation import Observation
from tests.helpers import (
    make_admin,
    make_dictionary,
    make_group,
    make_media,
    make_observation,
    make_post,
    make_user,
    observation_payload,
)


def _url(search: bool) -> str:
    return V1.path(SearchRoutes.MEDIA if search else MediaRoutes.ROOT)


def _ids(response, search: bool) -> set:
    assert response.status_code == 200, response.text
    body = response.json()
    if search:
        assert body["total"] == len(body["items"])
        return {item["id"] for item in body["items"]}
    return {item["id"] for item in body}


async def _admin_scene(db):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    post = await make_post(db)
    observation = await make_observation(db, admin, post, ids["signal_type_id"])
    return admin, ids, observation


async def _created_observation(client, db, h, post_id, signal_type_id) -> Observation:
    """Through the API, so the units of the post are recorded (placement recorded)"""
    response = await client.post(V1.path(ObservationRoutes.CREATE), json=observation_payload(post_id, signal_type_id),
                                 headers=h)
    assert response.status_code == 200, response.text
    return await db.get(Observation, response.json()["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_post_ids_any_of(client, db, headers, search):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    made = []
    for _ in range(3):
        observation = await make_observation(db, admin, await make_post(db), ids["signal_type_id"])
        made.append((observation.post_id, (await make_media(db, observation, admin)).id))
    response = await client.get(_url(search), params={"post_ids": [made[0][0], made[1][0]]}, headers=headers(admin))
    assert _ids(response, search) == {made[0][1], made[1][1]}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_post_ids_outside_scope_are_dropped(client, db, headers, search):
    """A post outside media.view next to an own one is dropped; alone it answers 403 filter_outside_scope"""
    inside, outside = await make_post(db), await make_post(db)
    user = await make_user(db, perms=["media.view"], post_id=inside.id)
    ids = await make_dictionary(db)
    admin = await make_admin(db)
    own = (await make_media(db, await make_observation(db, admin, inside, ids["signal_type_id"]), admin)).id
    await make_media(db, await make_observation(db, admin, outside, ids["signal_type_id"]), admin)
    response = await client.get(_url(search), params={"post_ids": [inside.id, outside.id]}, headers=headers(user))
    assert _ids(response, search) == {own}
    response = await client.get(_url(search), params={"post_ids": [outside.id]}, headers=headers(user))
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "filter_outside_scope" and "post_id" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_post_ids_inside_scope_lists_that_post(client, db, headers, search):
    inside = await make_post(db)
    await make_post(db)
    user = await make_user(db, perms=["media.view"], post_id=inside.id)
    ids = await make_dictionary(db)
    media = await make_media(db, await make_observation(db, user, inside, ids["signal_type_id"]), user)
    response = await client.get(_url(search), params={"post_ids": [inside.id]}, headers=headers(user))
    assert _ids(response, search) == {media.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_observation_ids_any_of(client, db, headers, search):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    post = await make_post(db)
    made = {}
    for _ in range(3):
        observation = await make_observation(db, admin, post, ids["signal_type_id"])
        made[observation.id] = (await make_media(db, observation, admin)).id
    first, second, _ = made
    h = headers(admin)
    response = await client.get(_url(search), params={"observation_ids": [first, second]}, headers=h)
    assert _ids(response, search) == {made[first], made[second]}
    response = await client.get(_url(search), params={"observation_ids": [first, 987654, 0, -1]}, headers=h)
    assert _ids(response, search) == {made[first]}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_observation_ids_only_narrow(client, db, headers, search):
    """A column-value filter: an observation outside media.view (or unknown) gives nothing, never 403"""
    inside, outside = await make_post(db), await make_post(db)
    user = await make_user(db, perms=["media.view"], post_id=inside.id)
    ids = await make_dictionary(db)
    admin = await make_admin(db)
    own_observation = await make_observation(db, admin, inside, ids["signal_type_id"])
    own = (await make_media(db, own_observation, admin)).id
    foreign_observation = await make_observation(db, admin, outside, ids["signal_type_id"])
    await make_media(db, foreign_observation, admin)
    uh = headers(user)
    for asked, expected in (([foreign_observation.id], set()), ([987654], set()),
                            ([own_observation.id, foreign_observation.id], {own})):
        response = await client.get(_url(search), params={"observation_ids": asked}, headers=uh)
        assert _ids(response, search) == expected, asked


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_user_ids_any_of(client, db, headers, search):
    admin, _, observation = await _admin_scene(db)
    first, second, third = await make_user(db), await make_user(db), await make_user(db)
    made = {user.id: (await make_media(db, observation, user)).id for user in (first, second, third)}
    response = await client.get(_url(search), params={"user_ids": [first.id, second.id]}, headers=headers(admin))
    assert _ids(response, search) == {made[first.id], made[second.id]}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_corps_ids_any_of(client, db, headers, search):
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    made = {}
    corps_list = [await make_group(db, kind="corps") for _ in range(3)]
    for corps in corps_list:
        observation = await _created_observation(client, db, h, (await make_post(db, group_id=corps.id)).id,
                                                 ids["signal_type_id"])
        made[corps.id] = (await make_media(db, observation, admin)).id
    a, b, _ = corps_list
    for placement in ("recorded", "current"):
        params = {"corps_ids": [a.id, b.id], "placement": placement}
        assert _ids(await client.get(_url(search), params=params, headers=h), search) == {made[a.id], made[b.id]}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_brigade_ids_any_of(client, db, headers, search):
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    corps = await make_group(db, kind="corps")
    brigades = [await make_group(db, parent_id=corps.id, kind="brigade") for _ in range(3)]
    made = {}
    for brigade in brigades:
        observation = await _created_observation(client, db, h, (await make_post(db, group_id=brigade.id)).id,
                                                 ids["signal_type_id"])
        made[brigade.id] = (await make_media(db, observation, admin)).id
    a, b, c = brigades
    params = {"brigade_ids": [a.id, b.id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == {made[a.id], made[b.id]}
    # every kind given holds: the corps and one of the brigades
    params = {"corps_ids": [corps.id], "brigade_ids": [c.id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == {made[c.id]}
    # an id of another kind matches nothing
    params = {"brigade_ids": [corps.id]}
    assert _ids(await client.get(_url(search), params=params, headers=h), search) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name, value", [("corps_id", 1), ("brigade_id", 1), ("post_id", 1), ("user_id", 1),
                                         ("observation_id", 1)])
async def test_media_single_is_not_a_filter(client, db, headers, search, name, value):
    """The singles were replaced by the plurals: like any parameter the list does not know, 422 extra_forbidden"""
    admin = await make_admin(db)
    response = await client.get(_url(search), params={name: value}, headers=headers(admin))
    assert response.status_code == 422, response.text
    items = response.json()["errors"]
    assert [(item["code"], item["parameter"]) for item in items] == [("extra_forbidden", name)]


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_duration_range(client, db, headers, search):
    admin, _, observation = await _admin_scene(db)
    short = await make_media(db, observation, admin, media_type="video", duration_seconds=5.0)
    middle = await make_media(db, observation, admin, media_type="video", duration_seconds=30.5)
    long = await make_media(db, observation, admin, media_type="video", duration_seconds=600.0)
    await make_media(db, observation, admin)    # an image: no duration, never in a duration range
    h = headers(admin)
    url = _url(search)
    assert _ids(await client.get(url, params={"duration_from": 10}, headers=h), search) == {middle.id, long.id}
    assert _ids(await client.get(url, params={"duration_to": 30.5}, headers=h), search) == {short.id, middle.id}
    both = {"duration_from": 5, "duration_to": 100}
    assert _ids(await client.get(url, params=both, headers=h), search) == {short.id, middle.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name", ["duration_from", "duration_to"])
async def test_media_duration_is_not_negative(client, db, headers, search, name):
    admin = await make_admin(db)
    response = await client.get(_url(search), params={name: -1}, headers=headers(admin))
    assert response.status_code == 422, response.text
    first = response.json()["errors"][0]
    assert (first["code"], first["parameter"]) == ("greater_than_equal", name)


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name", ["duration_from", "duration_to"])
@pytest.mark.parametrize("value", ["1e400", "-1e400", "inf", "-inf", "nan"])
async def test_media_duration_is_finite(client, db, headers, search, name, value):
    """1e400 parses to inf: it must never reach SQL (pymysql refuses it, 500); pydantic's finite_number answers 422"""
    admin = await make_admin(db)
    response = await client.get(_url(search), params={name: value}, headers=headers(admin))
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "validation_error"
    first = response.json()["errors"][0]
    assert (first["code"], first["parameter"]) == ("finite_number", name)


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_codecs_exact(client, db, headers, search):
    admin, _, observation = await _admin_scene(db)
    h264 = await make_media(db, observation, admin, media_type="video", video_codec="h264", audio_codec="aac")
    hevc = await make_media(db, observation, admin, media_type="video", video_codec="hevc", audio_codec="opus")
    silent = await make_media(db, observation, admin, media_type="video", video_codec="h264")
    h = headers(admin)
    url = _url(search)
    assert _ids(await client.get(url, params={"video_codec": "h264"}, headers=h), search) == {h264.id, silent.id}
    assert _ids(await client.get(url, params={"video_codec": "h26"}, headers=h), search) == set()
    assert _ids(await client.get(url, params={"audio_codec": "opus"}, headers=h), search) == {hevc.id}
    both = {"video_codec": "h264", "audio_codec": "aac"}
    assert _ids(await client.get(url, params=both, headers=h), search) == {h264.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name", ["video_codec", "audio_codec"])
async def test_media_codec_is_at_most_64_characters(client, db, headers, search, name):
    admin = await make_admin(db)
    response = await client.get(_url(search), params={name: "a" * 65}, headers=headers(admin))
    assert response.status_code == 422, response.text
    first = response.json()["errors"][0]
    assert (first["code"], first["parameter"]) == ("string_too_long", name)


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("name", ["video_codec", "audio_codec"])
@pytest.mark.parametrize("value", ["", "H264", "h 264", "h264\u0007", "pcm-s16le", "<b>"])
async def test_media_codec_follows_the_ffprobe_name_grammar(client, db, headers, search, name, value):
    """A codec is an ffprobe codec name (lower-case letters, digits, underscore), not free text; empty answers 422"""
    admin = await make_admin(db)
    response = await client.get(_url(search), params={name: value}, headers=headers(admin))
    assert response.status_code == 422, response.text
    first = response.json()["errors"][0]
    assert (first["code"], first["parameter"]) == ("string_pattern_mismatch", name)


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_codec_with_underscore_matches(client, db, headers, search):
    admin, _, observation = await _admin_scene(db)
    pcm = await make_media(db, observation, admin, media_type="video", video_codec="h264", audio_codec="pcm_s16le")
    response = await client.get(_url(search), params={"audio_codec": "pcm_s16le"}, headers=headers(admin))
    assert _ids(response, search) == {pcm.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_file_hash_exact(client, db, headers, search):
    admin, _, observation = await _admin_scene(db)
    wanted = await make_media(db, observation, admin, file_hash="ab" * 32)
    await make_media(db, observation, admin, file_hash="cd" * 32)
    response = await client.get(_url(search), params={"file_hash": "ab" * 32}, headers=headers(admin))
    assert _ids(response, search) == {wanted.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("value", ["AB" * 32, "aB" * 32])
async def test_media_file_hash_in_either_case(client, db, headers, search, value):
    """Hashes are stored in lower case; a value in upper or mixed case finds the same row"""
    admin, _, observation = await _admin_scene(db)
    wanted = await make_media(db, observation, admin, file_hash="ab" * 32)
    await make_media(db, observation, admin, file_hash="cd" * 32)
    response = await client.get(_url(search), params={"file_hash": value}, headers=headers(admin))
    assert _ids(response, search) == {wanted.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("value", ["ab" * 31, "zz" * 32, "ab" * 33])
async def test_media_file_hash_is_64_hex(client, db, headers, search, value):
    admin = await make_admin(db)
    response = await client.get(_url(search), params={"file_hash": value}, headers=headers(admin))
    assert response.status_code == 422, response.text
    first = response.json()["errors"][0]
    assert (first["code"], first["parameter"]) == ("string_pattern_mismatch", "file_hash")


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_media_sorted_by_duration(client, db, headers, search):
    admin, _, observation = await _admin_scene(db)
    rows = [await make_media(db, observation, admin, media_type="video", duration_seconds=seconds)
            for seconds in (30.0, 5.0, 600.0)]
    image = await make_media(db, observation, admin)    # no duration
    params = {"sort_by": "duration_seconds", "sort_order": "descending_nulls_last"}
    response = await client.get(_url(search), params=params, headers=headers(admin))
    assert response.status_code == 200, response.text
    items = response.json()["items"] if search else response.json()
    assert [item["id"] for item in items] == [rows[2].id, rows[0].id, rows[1].id, image.id]


async def _thumbnail_rows(db, observation, admin) -> list:
    """Fixed rows covering every thumbnail_status at the default render limit"""
    side = int((settings.storage.imgproxy.max_src_resolution_mp * 1_000_000) ** 0.5)
    return [
        await make_media(db, observation, admin, width=100, height=100),                    # ready
        await make_media(db, observation, admin),                                           # ready (size unknown)
        await make_media(db, observation, admin, width=100, height=None),                   # ready (half a size)
        await make_media(db, observation, admin, width=0, height=100),                      # ready (half a size)
        await make_media(db, observation, admin, width=side + 10, height=side + 10),       # unsupported
        await make_media(db, observation, admin, media_type="video"),                       # pending
        await make_media(db, observation, admin, media_type="video", poster_status=None),   # pending
        await make_media(db, observation, admin, media_type="video", poster_status="processing"),
        await make_media(db, observation, admin, media_type="video", poster_status="ready",
                         width=side + 10, height=side + 10),                                # ready (a video)
        await make_media(db, observation, admin, media_type="video", poster_status="failed"),
        await make_media(db, observation, admin, media_type="video", poster_status="unsupported"),
        await make_media(db, observation, admin, media_type="audio"),                       # unsupported
    ]


async def _assert_thumbnail_filters_match(client, h, search, rows) -> None:
    """thumbnail_status=<s> lists exactly the rows whose derived status is s; has_thumbnail=true / false exactly the
    rows whose status is / is not ready"""
    for status in ThumbnailStatus:
        response = await client.get(_url(search), params={"thumbnail_status": status.value}, headers=h)
        assert _ids(response, search) == {row.id for row in rows if row.thumbnail_status == status.value}, status
    ready = {row.id for row in rows if row.thumbnail_status == ThumbnailStatus.READY.value}
    assert _ids(await client.get(_url(search), params={"has_thumbnail": "true"}, headers=h), search) == ready
    not_ready = {row.id for row in rows} - ready
    assert _ids(await client.get(_url(search), params={"has_thumbnail": "false"}, headers=h), search) == not_ready


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_thumbnail_status_filter_matches_property(client, db, headers, search):
    """Fixed rows of every status: the SQL filter lists exactly the rows whose derived thumbnail_status is the value"""
    admin, _, observation = await _admin_scene(db)
    rows = await _thumbnail_rows(db, observation, admin)
    assert {row.thumbnail_status for row in rows} == {status.value for status in ThumbnailStatus}
    h = headers(admin)
    await _assert_thumbnail_filters_match(client, h, search, rows)
    response = await client.get(_url(search), params={"thumbnail_status": "gone"}, headers=h)
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_has_thumbnail_false_lists_a_video_without_poster_status(client, db, headers, search):
    """A video whose poster_status is NULL is pending: has_thumbnail=false lists it, true does not"""
    admin, _, observation = await _admin_scene(db)
    video = await make_media(db, observation, admin, media_type="video", poster_status=None)
    h = headers(admin)
    assert video.id in _ids(await client.get(_url(search), params={"has_thumbnail": "false"}, headers=h), search)
    assert video.id not in _ids(await client.get(_url(search), params={"has_thumbnail": "true"}, headers=h), search)


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_thumbnail_filters_follow_the_render_limit(client, db, headers, search, monkeypatch):
    """A lower storage.imgproxy.max_src_resolution_mp turns the 100x100 image unsupported in the filter and the
    property together; an image of half a size stays ready"""
    admin, _, observation = await _admin_scene(db)
    rows = await _thumbnail_rows(db, observation, admin)
    monkeypatch.setattr(settings.storage.imgproxy, "max_src_resolution_mp", 0.005)
    assert rows[0].thumbnail_status == ThumbnailStatus.UNSUPPORTED.value
    assert [row.thumbnail_status for row in rows[1:4]] == [ThumbnailStatus.READY.value] * 3
    await _assert_thumbnail_filters_match(client, headers(admin), search, rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_unit_and_uploader_filters_never_widen_the_scope(client, db, headers, search):
    """A user with media.view at one post naming a foreign corps or brigade is refused (403 filter_outside_scope:
    nothing it names is within its rights), a foreign uploader only narrows: never anything outside media.view"""
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    corps = await make_group(db, kind="corps")
    brigade = await make_group(db, parent_id=corps.id, kind="brigade")
    foreign_post = await make_post(db, group_id=brigade.id)
    foreign = await make_media(db, await _created_observation(client, db, h, foreign_post.id, ids["signal_type_id"]),
                               admin)
    home = await make_post(db)
    user = await make_user(db, perms=["media.view"], post_id=home.id)
    own = await make_media(db, await make_observation(db, user, home, ids["signal_type_id"]), admin)
    uh = headers(user)
    assert _ids(await client.get(_url(search), headers=uh), search) == {own.id}
    for placement in ("recorded", "current"):
        for params in ({"corps_ids": [corps.id]}, {"brigade_ids": [brigade.id]}):
            response = await client.get(_url(search), params={**params, "placement": placement}, headers=uh)
            assert response.status_code == 403 and response.json()["code"] == "filter_outside_scope", (params, placement)
    # the foreign uploader also uploaded at the user's post: only that file
    assert _ids(await client.get(_url(search), params={"user_ids": [admin.id]}, headers=uh), search) == {own.id}
    assert foreign.id in _ids(await client.get(_url(search), params={"user_ids": [admin.id]}, headers=h), search)
