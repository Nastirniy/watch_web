"""Helpers of the upload and media tests shared across areas (media, units, events, guides, audit, infra)"""

import base64
import io

from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.enums.routes import MediaRoutes, PostRoutes
from app.backend.models.upload_session import UploadSession
from app.backend.workers.media_worker import MediaWorker
from tests.helpers import make_admin, make_dictionary, make_group, make_observation, make_post, make_user

CREATE = V1.path(MediaRoutes.UPLOADS)
SESSION = V1.path(MediaRoutes.UPLOAD_SESSION)
COMPLETE = V1.path(MediaRoutes.UPLOAD_SESSION_COMPLETE)
CHUNK = {"Content-Type": "application/offset+octet-stream"}


def make_png(width=64, height=48) -> bytes:
    from PIL import Image
    img = Image.new("RGB", (width, height), (10, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_create_body(observation_id: int, data: bytes, **overrides) -> dict:
    body = {"observation_id": observation_id, "media_type": "image", "original_filename": "photo.png",
            "expected_size": len(data), "content_type": "image/png"}
    body.update(overrides)
    return body


async def make_upload_observation(db, admin, post):
    ids = await make_dictionary(db)
    return await make_observation(db, admin, post, ids["signal_type_id"])


async def open_upload_session(client, headers, admin, observation, data, sent: int):
    """An upload session of the observation with `sent` bytes received; its id"""
    created = await client.post(CREATE, json=make_create_body(observation.id, data), headers=headers(admin))
    assert created.status_code == 201, created.text
    upload_id = created.json()["id"]
    if sent:
        chunk = await client.patch(V1.path(MediaRoutes.UPLOAD_SESSION, upload_id=upload_id), content=data[:sent],
                                   headers={**CHUNK, "Upload-Offset": "0", **headers(admin)})
        assert chunk.status_code == 204, chunk.text
    return upload_id


async def stored_upload(db, upload_id) -> UploadSession:
    return (await db.exec(select(UploadSession).where(col(UploadSession.id) == upload_id)
                          .execution_options(populate_existing=True))).one()


def upload_part_path(storage, upload_id):
    return storage / "_tmp" / "uploads" / f"{upload_id}.part"


NGINX_UPLOAD = V1.path(MediaRoutes.NGINX_UPLOAD)


def make_nginx_temp_file(directory, name="0000000001", data=None):
    path = directory / name
    path.write_bytes(data if data is not None else make_png())
    return path


def post_nginx_upload(client, headers, user, observation, path, filename="photo.png", media_type="image"):
    return client.post(
        NGINX_UPLOAD, params={"observation_id": observation.id, "media_type": media_type},
        headers={"X-File-Name": str(path), "X-Original-Filename": filename, "Content-Type": "image/png", **headers(user)},
        content=b"",
    )


BOUNDARY = b"filename-probe"
MULTIPART = {"Content-Type": "multipart/form-data; boundary=" + BOUNDARY.decode()}


def raw_multipart(fields: dict, filename: bytes, data: bytes, content_type: bytes) -> bytes:
    """A multipart body written by hand: httpx cannot send a file name that is not valid UTF-8"""
    parts = [b"--" + BOUNDARY + b'\r\nContent-Disposition: form-data; name="' + name.encode() + b'"\r\n\r\n'
             + str(value).encode() + b"\r\n" for name, value in fields.items()]
    parts.append(b"--" + BOUNDARY + b'\r\nContent-Disposition: form-data; name="file"; filename="' + filename
                 + b'"\r\nContent-Type: ' + content_type + b"\r\n\r\n" + data + b"\r\n")
    return b"".join(parts) + b"--" + BOUNDARY + b"--\r\n"


PNG_BYTES = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
             + b"\x90wS\xde" + b"\x00\x00\x00\x00IEND\xaeB`\x82")


async def make_media_scene(db, perms=("media.view", "media.create")):
    post = await make_post(db)
    ids = await make_dictionary(db)
    user = await make_user(db, perms=list(perms), post_id=post.id)
    observation = await make_observation(db, user, post, ids["signal_type_id"])
    return user, observation


# The first bytes of an MP4 file: enough for the MIME detection and the header check of an upload
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + bytes(200)


def decode_source(accel_path: str) -> str:
    """local:/// source encoded in the last path segment of an imgproxy path"""
    segment = accel_path.rsplit("/", 1)[1].split(".")[0]
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)).decode()


DATA = make_png(200, 150)


def move_post_url(post) -> str:
    return V1.path(PostRoutes.POST_BY_ID, post_id=post.id)


def make_move_body(scene, **extra) -> dict:
    """A post move as a form sends it: the target and the place it saw"""
    return {"group_id": scene.there.id, "expected_group_id": scene.home.id, **extra}


def make_media_worker(session_maker, storage) -> MediaWorker:
    return MediaWorker(session_maker, storage, name="media@test:1", extractor=lambda source, target: None,
                       storyboard_extractor=lambda *args: None)


class MoveScene:
    """An administrator, two groups, a post in the first with an observation and an upload of 10 bytes running"""

    def __init__(self, admin, home, there, post, observation, upload_id):
        self.admin, self.home, self.there, self.post = admin, home, there, post
        self.observation, self.upload_id = observation, upload_id


async def make_move_scene(client, db, headers, sent: int = 10) -> MoveScene:
    admin = await make_admin(db)
    home, there = await make_group(db), await make_group(db)
    post = await make_post(db, group_id=home.id)
    observation = await make_upload_observation(db, admin, post)
    upload_id = await open_upload_session(client, headers, admin, observation, DATA, sent)
    return MoveScene(admin, home, there, post, observation, upload_id)


async def make_waiting_move(client, headers, scene) -> int:
    answer = await client.put(move_post_url(scene.post), json=make_move_body(scene), headers=headers(scene.admin))
    assert answer.status_code == 202, answer.text
    return answer.json()["id"]
