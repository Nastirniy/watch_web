"""Helpers of the upload and media tests shared across areas (media, units, events, guides, audit, infra)"""

import base64
import io

from sqlmodel import select

from app.backend.api.v1 import V1
from app.backend.enums.routes import MediaRoutes
from app.backend.models.upload_session import UploadSession
from tests.helpers import make_dictionary, make_observation, make_post, make_user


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
    return (await db.exec(select(UploadSession).where(UploadSession.id == upload_id)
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
