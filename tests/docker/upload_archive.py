"""Uploads against archives of their parents on MariaDB (innodb_snapshot_isolation): the races the SQLite tests
cannot run. An upload decides its scope before its locks and the state (archived post, archived observation) on the
locked rows (api/shared/helpers/media/uploads.load_observation_for_upload, MediaManager._lock_parents): nothing may
land in an archived parent.

Not part of the pytest suite. It needs a throwaway MariaDB 11.8 and the API of the checked-out commit started
against it in the development environment (the seeded administrator logs in with certificate data in the body):

    docker run -d --name ww-upload-archive -p 127.0.0.1:33151:3306 -e MARIADB_DATABASE=radio_monitoring \
        -e MARIADB_USER=radio_user -e MARIADB_PASSWORD=check_password -e MARIADB_ROOT_PASSWORD=check_root \
        mariadb:11.8 --default-time-zone=+00:00
    # MYSETTINGS_APP__ENVIRONMENT=development, MYSETTINGS_DATABASE__HOST=127.0.0.1, __PORT=33151, __NAME, __USER,
    # __PASSWORD as above, MYSETTINGS_STORAGE__UPLOAD_PATH / __TEMP_PATH in a scratch folder, then:
    venv/Scripts/python -m app.backend.cli.migrations_manager migrate
    venv/Scripts/python -m uvicorn app.main:fastapi_app --host 127.0.0.1 --port 33152
    venv/Scripts/python tests/docker/upload_archive.py        # UPLOAD_ARCHIVE_API, UPLOAD_ARCHIVE_DB_PORT
    # no media worker: one pair at a time is all that writes media_files (the general log is read per pair)
    docker rm -f -v ww-upload-archive

Every pair runs at once, each request on its own connection, 20 pairs per scenario; the archive starts 0 to 315 ms
after the upload (pair by pair), so that both orders and the overlap in between happen:
  D-O  POST /media/upload                    against the archive of its observation
  D-P  POST /media/upload                    against the archive of its post
  S-O  POST /media/uploads (a new session)   against the archive of its observation
  S-P  POST /media/uploads                   against the archive of its post
  C-O  POST /media/uploads/{id}/complete     against the archive of its observation (the bytes are there)
  C-P  POST /media/uploads/{id}/complete     against the archive of its post
No answer may be a 5xx (error 1020 of the snapshot isolation shows as a 500). After every pair the database is read
(the data only read): a media row of the pair exists only when the upload answered 200, and no session of the pair
is left open or completing after the archive. Whether a stored file came before the archive is read from the
server's general log (switched on here, as root, on the throwaway server; microseconds of one clock): the INSERT
INTO media_files of the pair must have reached the server before the archive's UPDATE ... is_deleted=1. The insert
holds its shared locks until its commit and the archive waits for them, so an insert after that update is a file
that landed in an archived parent. Exit 0 when nothing is wrong; the counts per scenario, request, status and code
are printed, with how many stored files came before their archive.
"""
from __future__ import annotations

import collections
import io
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Counter, List, Optional, Set, Tuple

import pymysql
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.backend.api.v1 import V1  # paths from the route enums, CLAUDE.md
from app.backend.enums.routes import (
    AuthRoutes,
    CategoryRoutes,
    MediaRoutes,
    ObservationRoutes,
    PostRoutes,
    SignalTypeRoutes,
)

API = os.environ.get("UPLOAD_ARCHIVE_API", "http://127.0.0.1:33152")
DB_PORT = int(os.environ.get("UPLOAD_ARCHIVE_DB_PORT", "33151"))
PAIRS = int(os.environ.get("UPLOAD_ARCHIVE_PAIRS", "20"))
ROOT_PASSWORD = os.environ.get("UPLOAD_ARCHIVE_DB_ROOT_PASSWORD", "check_root")
ARCHIVE_UPDATE = {"observation.archive": "UPDATE observations SET%is_deleted=1%",
                  "post.archive": "UPDATE posts SET%is_deleted=1%"}
LOGIN = {
    "certificate_cn": "admin@radiomonitoring.local",
    "certificate_serial": "ABC123DEF456",
    "certificate_fingerprint": "12:34:56:78:90:AB:CD:EF:12:34:56:78:90:AB:CD:EF:12:34:56:78",
}
RUN = str(int(time.time()))[-6:]
CHUNK = {"Content-Type": "application/offset+octet-stream"}
Call = Callable[[requests.Session], requests.Response]

problems: List[tuple] = []
counts: Counter[tuple] = collections.Counter()
headers: dict = {}


def make_png() -> bytes:
    from PIL import Image
    image = Image.new("RGB", (64, 48), (10, 120, 200))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


PNG = make_png()


def ok(response: requests.Response) -> dict:
    assert response.status_code in (200, 201), (response.request.method, response.url, response.status_code, response.text)
    return response.json()


def together(*calls: Call) -> List[requests.Response]:
    """The calls at once, each on its own connection; the responses in the order of the calls"""
    barrier = threading.Barrier(len(calls))
    out: List[Optional[requests.Response]] = [None] * len(calls)

    def run(index: int, call: Call) -> None:
        with requests.Session() as session:
            session.headers.update(headers)
            barrier.wait()
            out[index] = call(session)

    threads = [threading.Thread(target=run, args=(index, call)) for index, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return [response for response in out if response is not None]


def rows(sql: str, *params: object) -> List[tuple]:
    connection = pymysql.connect(host="127.0.0.1", port=DB_PORT, user="root", password=ROOT_PASSWORD,
                                 database="radio_monitoring", autocommit=True)
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return list(cursor.fetchall())
    finally:
        connection.close()


def note(scenario: str, pair: int, name: str, response: requests.Response, allowed: Set[Tuple[int, str]]) -> None:
    code = response.json().get("code", "") if response.status_code >= 400 else ""
    counts[(scenario, name, response.status_code, code)] += 1
    if (response.status_code, code) not in allowed:
        problems.append((scenario, pair, name, response.status_code, response.text[:300]))


def check_state(scenario: str, pair: int, observation_id: int, archive_event: str, archived_id: int,
                upload: requests.Response, archive: requests.Response) -> None:
    media = rows("SELECT id FROM media_files WHERE observation_id = %s", observation_id)
    stored = upload.status_code == 200 and scenario[0] != "S"
    if bool(media) != stored or len(media) > 1:
        problems.append((scenario, pair, "media rows against the upload's answer", media, upload.status_code))
    if archive.status_code != 200:
        problems.append((scenario, pair, "the archive did not happen", archive.status_code, archive.text[:200]))
        return
    if not rows("SELECT id FROM audit_logs WHERE event = %s AND resource_id = %s", archive_event, archived_id):
        problems.append((scenario, pair, "no audit row of the archive"))
    archived_at = rows("SELECT MIN(event_time) FROM mysql.general_log WHERE argument LIKE %s",
                       ARCHIVE_UPDATE[archive_event])[0][0]
    inserted = rows("SELECT event_time FROM mysql.general_log WHERE argument LIKE 'INSERT INTO media_files%%'")
    if archived_at is None or len(inserted) != len(media):
        problems.append((scenario, pair, "the general log does not show the pair", archived_at, inserted, media))
        return
    for (inserted_at,) in inserted:
        if inserted_at >= archived_at:
            problems.append((scenario, pair, "a media row landed in an archived parent", media, inserted_at,
                             archived_at))
        else:
            counts[(scenario, "stored before the archive", 200, "")] += 1
    pending = rows("SELECT id, status FROM upload_sessions WHERE observation_id = %s AND status IN ('open', 'completing')",
                   observation_id)
    if pending:
        problems.append((scenario, pair, "a session left pending in an archived parent", pending))


def main() -> int:
    rows("SET GLOBAL log_output = 'TABLE'")
    rows("SET GLOBAL general_log = ON")
    token = requests.post(API + V1.path(AuthRoutes.LOGIN), json=LOGIN, timeout=10)
    assert token.status_code == 200, token.text
    headers["Authorization"] = f"Bearer {token.json()['access_token']}"

    category = ok(requests.post(API + V1.path(CategoryRoutes.CREATE), headers=headers,
                                json={"name": f"Race cat {RUN}", "alias": f"race{RUN}"}))["id"]
    signal_type = ok(requests.post(API + V1.path(SignalTypeRoutes.CREATE), headers=headers,
                                   json={"code": f"R{RUN}", "name": f"Race signal {RUN}", "category_id": category}))["id"]

    def post(name: str) -> int:
        return ok(requests.post(API + V1.path(PostRoutes.ROOT), headers=headers,
                                json={"name": f"Post {RUN} {name}", "code": f"U{RUN}{name}"}))["id"]

    def observation(post_id: int) -> int:
        return ok(requests.post(API + V1.path(ObservationRoutes.CREATE), headers=headers, json={
            "post_id": post_id, "signal_type_id": signal_type,
            "frequencies": [{"kind": "rc", "frequency_min": "100.000", "frequency_max": "200.000"}],
        }))["id"]

    def session_body(observation_id: int) -> dict:
        return {"observation_id": observation_id, "media_type": "image", "original_filename": "photo.png",
                "expected_size": len(PNG), "content_type": "image/png"}

    def direct(observation_id: int) -> Call:
        return lambda session: session.post(
            API + V1.path(MediaRoutes.UPLOAD), data={"observation_id": observation_id, "media_type": "image"},
            files={"file": ("photo.png", PNG, "image/png")}, timeout=60)

    def create(observation_id: int) -> Call:
        return lambda session: session.post(API + V1.path(MediaRoutes.UPLOADS), json=session_body(observation_id),
                                            timeout=60)

    def complete(observation_id: int) -> Call:
        upload_id = ok(requests.post(API + V1.path(MediaRoutes.UPLOADS), headers=headers,
                                     json=session_body(observation_id), timeout=30))["id"]
        sent = requests.patch(API + V1.path(MediaRoutes.UPLOAD_SESSION, upload_id=upload_id), data=PNG,
                              headers={**headers, **CHUNK, "Upload-Offset": "0"}, timeout=30)
        assert sent.status_code == 204, sent.text
        return lambda session: session.post(
            API + V1.path(MediaRoutes.UPLOAD_SESSION_COMPLETE, upload_id=upload_id), timeout=60)

    refused = {(404, "observation_not_found"), (409, "post_archived")}
    uploads = {
        "D": ("upload", direct, {(200, ""), *refused}),
        "S": ("create", create, {(201, ""), *refused}),
        # an archive that came first cancelled the session: 410 with its final status
        "C": ("complete", complete, {(200, ""), *refused, (410, "upload_session_closed")}),
    }
    shared_post = post("shared")
    for kind, (name, make_call, allowed) in uploads.items():
        for target in ("O", "P"):
            scenario = f"{kind}-{target}"
            for pair in range(PAIRS):
                post_id = shared_post if target == "O" else post(f"{kind}{pair}")
                observation_id = observation(post_id)
                if target == "O":
                    url = API + V1.path(ObservationRoutes.OBSERVATION_ARCHIVE, observation_id=observation_id)
                    event, archived_id = "observation.archive", observation_id
                else:
                    url = API + V1.path(PostRoutes.POST_ARCHIVE, post_id=post_id)
                    event, archived_id = "post.archive", post_id
                call = make_call(observation_id)
                rows("TRUNCATE mysql.general_log")

                def archive_call(session: requests.Session, url: str = url, wait: float = (pair % 10) * 0.035
                                 ) -> requests.Response:
                    time.sleep(wait)
                    return session.post(url, timeout=60)

                upload, archive = together(call, archive_call)
                note(scenario, pair, name, upload, allowed)
                note(scenario, pair, "archive", archive, {(200, "")})
                check_state(scenario, pair, observation_id, event, archived_id, upload, archive)

    for key in sorted(counts):
        print(*key, counts[key])
    for problem in problems:
        print("PROBLEM", *problem)
    print("problems:", len(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
