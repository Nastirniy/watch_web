"""Public media images stop with their media (owner, 2026-12-15).

Every public /media-images/ URL (list thumbnail_urls, share links, storyboard sheets) carries its media id inside the
signed imgproxy path, where nginx reads it (the map in nginx-http.conf) to ask the API with auth_request whether the
media is still live: GET /internal/media-images/{media_id}, 204 or 404, without a token (the signed URL is the
capability). An archived media's links stop, a restored one's work again while they have not expired.
"""
from datetime import datetime, timezone
from urllib.parse import urlsplit

import pytest

from app.backend.api.v1 import V1
from app.backend.config import settings
from app.backend.enums.routes import MediaRoutes, SystemRoutes
from app.backend.models.media import MediaFile
from app.backend.services.media.image_access import MEDIA_IMAGE_URI_HEADER, link_is_signed
from app.backend.services.media.imgproxy import ImgproxySigner
from app.backend.services.media.urls import internal_url, public_url, storyboard_sheet_url
from tests.helpers import make_dictionary, make_media, make_observation, make_post, make_user
from tests.nginx_helpers import media_image_id_of

PERMS = ["media.view", "media.create", "media.archive"]


KEY = "943b421c9eb07c830af81030552c86009268de4e532ba2ee2eab8247c6da0881"
SALT = "520f986b998545b4785e0defbc4f3c1203f22de2374a3d53cb7a7fe9fea309c5"


def access_url(media_id: int) -> str:
    return SystemRoutes.MEDIA_IMAGE_ACCESS.value.format(media_id=media_id)


def signed_uri(media_id: int) -> str:
    """The URI of a public image of the media, as nginx passes it: the API's own signature"""
    url, _ = public_url(MediaFile(id=media_id, media_type="image", file_path="a/b.jpg"), "medium", "auto", 3600)
    return urlsplit(url).path


async def ask(client, media_id: int, uri=None):
    """nginx's subrequest: the id it read and the URI in X-Media-Image-Uri"""
    uri = signed_uri(media_id) if uri is None else uri
    return await client.get(access_url(media_id), headers={MEDIA_IMAGE_URI_HEADER: uri})


@pytest.fixture
def keyed_signer(monkeypatch):
    monkeypatch.setattr(settings.storage.imgproxy, "key", KEY)
    monkeypatch.setattr(settings.storage.imgproxy, "salt", SALT)


async def _scene(db):
    post = await make_post(db)
    ids = await make_dictionary(db)
    user = await make_user(db, perms=PERMS, post_id=post.id)
    observation = await make_observation(db, user, post, ids["signal_type_id"])
    return user, observation


# ---------------------------------------------------------------- the check nginx asks

@pytest.mark.asyncio
async def test_a_live_media_answers_204_without_a_token(client, db):
    user, observation = await _scene(db)
    media = await make_media(db, observation, user)
    response = await ask(client, media.id)
    assert response.status_code == 204, response.text
    assert response.content == b""


@pytest.mark.asyncio
async def test_an_archived_media_answers_404_and_a_restored_one_204_again(client, db, headers):
    user, observation = await _scene(db)
    media = await make_media(db, observation, user)

    archived = await client.post(V1.path(MediaRoutes.MEDIA_ARCHIVE, media_id=media.id), headers=headers(user))
    assert archived.status_code == 200, archived.text
    gone = await ask(client, media.id)
    assert gone.status_code == 404
    assert gone.json()["code"] == "media_not_found"

    restored = await client.post(V1.path(MediaRoutes.MEDIA_RESTORE, media_id=media.id), headers=headers(user))
    assert restored.status_code == 200, restored.text
    assert (await ask(client, media.id)).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("media_id", [0, -1, 999999, 2 ** 31, 9999999999])
async def test_an_unknown_or_out_of_range_id_answers_404(client, db, media_id):
    response = await ask(client, media_id, uri=signed_uri(media_id) if media_id > 0 else f"/media-images/unsafe/cb:{media_id}/x")
    assert response.status_code == 404
    assert response.json()["code"] == "media_not_found"


@pytest.mark.asyncio
async def test_the_answer_says_nothing_but_whether_the_link_works(client, db):
    """Only the status: no id, path, observation or post in the body or the headers"""
    user, observation = await _scene(db)
    media = await make_media(db, observation, user)
    live = await ask(client, media.id)
    assert live.status_code == 204 and live.content == b""
    assert media.file_path not in str(live.headers)
    gone = (await ask(client, media.id + 1000)).json()
    assert set(gone) == {"type", "title", "status", "detail", "instance", "code"}


# ---------------------------------------------------------------- a forged URI is no oracle of live ids

@pytest.mark.asyncio
@pytest.mark.usefixtures("keyed_signer")
async def test_a_live_media_with_a_forged_uri_answers_like_a_gone_one(client, db):
    """nginx reads the id before imgproxy checks the signature: the API checks it first, so a forged URI answers
    the 404 of a gone media (never imgproxy's 403 that would tell a live id apart)"""
    user, observation = await _scene(db)
    media = await make_media(db, observation, user)
    good = signed_uri(media.id)
    assert (await ask(client, media.id, good)).status_code == 204
    signature = good.split("/")[2]
    forged = good.replace(signature, ("A" if signature[0] != "A" else "B") + signature[1:])
    for uri in (forged, good.replace(signature, "unsafe"), None, "", good.replace(f"/cb:{media.id}/", f"/cb:{media.id + 1}/", 1)):
        headers = {} if uri is None else {MEDIA_IMAGE_URI_HEADER: uri}
        response = await client.get(access_url(media.id), headers=headers)
        assert response.status_code == 404, uri
        assert response.json()["code"] == "media_not_found"
    other = await ask(client, media.id + 1, good)
    assert other.status_code == 404, "a signed URI of one media checks no other id"


@pytest.mark.asyncio
@pytest.mark.usefixtures("keyed_signer")
async def test_a_forged_uri_reads_nothing_from_the_database(client, db, monkeypatch):
    import app.backend.api.system.media_images as route

    async def must_not_run(*args, **kwargs):
        raise AssertionError("a forged URI reached the database")

    monkeypatch.setattr(route, "media_is_live", must_not_run)
    response = await ask(client, 7, signed_uri(7).replace("/cb:7/", "/cb:7/x/", 1))
    assert response.status_code == 404


def test_link_is_signed_reads_the_shape_the_api_builds():
    signer = ImgproxySigner.from_hex(KEY, SALT)
    path = "/cb:42-17/rs:fit:300:300:0:0/exp:1/c291cmNl.webp"
    uri = f"/media-images/{signer.sign(path)}{path}"
    assert link_is_signed(signer, "/media-images", uri, 42)
    assert link_is_signed(signer, "/media-images/", uri, 42)
    assert not link_is_signed(signer, "/media-images", uri, 4), "cb:42 is not cb:4"
    assert not link_is_signed(signer, "/media-images", uri, 421)
    assert not link_is_signed(signer, "/other", uri, 42)
    assert not link_is_signed(signer, "/media-images", uri.replace("exp:1", "exp:2"), 42)
    assert not link_is_signed(signer, "/media-images", f"/media-images/{signer.sign(path)}", 42)
    assert not link_is_signed(signer, "/media-images", f"/media-images//cb:42{path}", 42)
    assert not link_is_signed(signer, "/media-images", "/media-images/\u00e9" + path, 42)
    unsigned = ImgproxySigner()
    assert link_is_signed(unsigned, "/media-images", f"/media-images/unsafe{path}", 42), "no key: imgproxy's unsafe"
    assert not link_is_signed(unsigned, "/media-images", f"/media-images/x{path}", 42)


def test_the_check_is_outside_the_versions_and_their_documents():
    """nginx's, never the web client's: no version publishes it and no OpenAPI document lists it"""
    from app.main import fastapi_app
    assert not SystemRoutes.MEDIA_IMAGE_ACCESS.value.startswith("/api/")
    document = V1.openapi(fastapi_app)
    assert SystemRoutes.MEDIA_IMAGE_ACCESS.value not in document["paths"]


# ---------------------------------------------------------------- every public URL carries its media id, signed

def _path(url: str) -> str:
    return urlsplit(url).path


@pytest.mark.asyncio
async def test_a_share_link_carries_its_media_id_where_nginx_reads_it(client, db, headers):
    user, observation = await _scene(db)
    media = await make_media(db, observation, user)
    response = await client.post(V1.path(MediaRoutes.MEDIA_SHARE, media_id=media.id), json={}, headers=headers(user))
    assert response.status_code == 200, response.text
    url = response.json()["url"]
    assert _path(url).startswith(settings.storage.imgproxy.public_prefix + "/")
    assert media_image_id_of(_path(url)) == media.id


@pytest.mark.asyncio
async def test_list_thumbnail_urls_carry_their_media_id(client, db, headers):
    user, observation = await _scene(db)
    media = await make_media(db, observation, user)
    info = (await client.get(V1.path(MediaRoutes.MEDIA_INFO, media_id=media.id), headers=headers(user))).json()
    assert info["thumbnail_urls"]
    for url in info["thumbnail_urls"].values():
        assert media_image_id_of(_path(url)) == media.id


def test_poster_and_storyboard_urls_carry_their_media_id_and_their_generation():
    stamp = datetime(2026, 9, 4, 12, 0, 0, tzinfo=timezone.utc)
    video = MediaFile(id=73, media_type="video", file_path="2026/09/02/obs_1/v.mp4", poster_status="ready",
                      poster_generated_at=stamp)
    url, _ = public_url(video, "medium", "auto", 3600)
    assert media_image_id_of(_path(url)) == 73
    assert f"/cb:73-{int(stamp.timestamp())}/" in url, "a regenerated poster still gets another URL"
    sheet = storyboard_sheet_url(73, 0, stamp, generated_at=stamp)
    assert media_image_id_of(_path(sheet)) == 73
    assert f"/cb:73-{int(stamp.timestamp())}/" in sheet
    assert media_image_id_of(_path(storyboard_sheet_url(73, 0, stamp))) == 73


def test_the_id_is_inside_the_signed_path(monkeypatch):
    """The cache buster is an imgproxy option, so the signature covers it: another id in the URL is another
    signature, which imgproxy refuses on the cache miss it causes"""
    monkeypatch.setattr(settings.storage.imgproxy, "key", "943b421c9eb07c830af81030552c86009268de4e532ba2ee2eab8247c6da0881")
    monkeypatch.setattr(settings.storage.imgproxy, "salt", "520f986b998545b4785e0defbc4f3c1203f22de2374a3d53cb7a7fe9fea309c5")
    image = MediaFile(id=5, media_type="image", file_path="a/b.jpg")
    expires = datetime(2030, 1, 1, tzinfo=timezone.utc)
    first, _ = public_url(image, "medium", "auto", 3600, expires_at=expires)
    other, _ = public_url(MediaFile(id=6, media_type="image", file_path="a/b.jpg"), "medium", "auto", 3600,
                          expires_at=expires)
    signature = _path(first).split("/")[2]
    assert signature != _path(other).split("/")[2]
    assert _path(first).replace("/cb:5/", "/cb:6/").split("/")[3:] == _path(other).split("/")[3:]


def test_a_public_url_is_stable_inside_a_window():
    image = MediaFile(id=5, media_type="image", file_path="a/b.jpg")
    assert public_url(image, "medium", "auto", 3600) == public_url(image, "medium", "auto", 3600)


def test_the_internal_thumbnail_path_is_unchanged():
    """X-Accel-Redirect paths (/_thumb/) are behind the API's own access check: no id, their cache keys stay"""
    image = MediaFile(id=5, media_type="image", file_path="a/b.jpg")
    path = internal_url(image, "medium", "auto")
    assert path is not None and "cb:" not in path
