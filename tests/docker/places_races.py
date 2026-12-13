"""Places races on MariaDB (innodb_snapshot_isolation): what the SQLite tests cannot run.

Not part of the pytest suite. Same setup as tests/docker/home_moves.py (a throwaway MariaDB 11.8, the API of the
checked-out commit started against it in development, the seeded administrator logs in with certificate data):

    PLACES_RACES_API=http://127.0.0.1:33118 venv/Scripts/python tests/docker/places_races.py

Every pair runs at once, each request on its own connection. No answer may be a 5xx (error 1020 or 1213 of the
snapshot isolation shows as 500 or 503):
  A  two POST /posts with the same new place_text: one place exists afterwards, both posts are bound to it    40 pairs
  B  a bind (POST /posts with place_id) against a merge of that place (200 and the post then follows the merge,
     or 409 place_archived; no post stays bound to the archived source)                                        20 pairs
  C  a bind against the archive of that place (200 or 409 place_archived)                                      20 pairs
  D  a PUT that moves the post to another group and binds a place, against a merge of that place              20 pairs
  E  two PUTs of one post, each with a different new place_text (both 200, the post has one of the two places)  20 pairs
Exit 0 when nothing is wrong; the counts per scenario, method, resource, status and code are printed.
"""
from __future__ import annotations

import collections
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Counter, Iterable, List, Optional, Set, Tuple

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.backend.api.v1 import V1  # paths from the route enums, CLAUDE.md
from app.backend.enums.routes import AuthRoutes, CorpsRoutes, PlaceRoutes, PostRoutes

API = os.environ.get("PLACES_RACES_API", "http://127.0.0.1:33118")
LOGIN = {
    "certificate_cn": "admin@radiomonitoring.local",
    "certificate_serial": "ABC123DEF456",
    "certificate_fingerprint": "12:34:56:78:90:AB:CD:EF:12:34:56:78:90:AB:CD:EF:12:34:56:78",
}
RUN = str(int(time.time()))[-6:]
Call = Callable[[requests.Session], requests.Response]

problems: List[tuple] = []
counts: Counter[tuple] = collections.Counter()
headers: dict = {}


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


def note(scenario: str, pair: int, responses: Iterable[Tuple[str, requests.Response]], allowed: Set[object]) -> None:
    for resource, response in responses:
        code = response.json().get("code", "") if response.status_code >= 400 else ""
        counts[(scenario, response.request.method, resource, response.status_code, code)] += 1
        if response.status_code not in allowed and (response.status_code, code) not in allowed:
            problems.append((scenario, pair, response.request.method, resource, response.status_code, response.text[:300]))


def get(path: str, **params: object) -> dict:
    return ok(requests.get(API + path, headers=headers, params=params, timeout=30))


def place_named(name: str) -> List[dict]:
    found = get(V1.path(PlaceRoutes.ROOT), q=name, include_deleted="true", page_size=50)
    return [item for item in found if item["name"] == name]


def main() -> int:
    token = requests.post(API + V1.path(AuthRoutes.LOGIN), json=LOGIN, timeout=10)
    assert token.status_code == 200, token.text
    headers["Authorization"] = f"Bearer {token.json()['access_token']}"

    def new_post(code: str, **fields: object) -> Call:
        body = {"name": f"Post {code}", "code": code, **fields}
        return lambda session: session.post(API + V1.path(PostRoutes.ROOT), json=body, timeout=30)

    def put_post(post_id: int, **fields: object) -> Call:
        url = API + V1.path(PostRoutes.POST_BY_ID, post_id=post_id)
        return lambda session: session.put(url, json=fields, timeout=30)

    def merge(source: int, target: int) -> Call:
        url = API + V1.path(PlaceRoutes.PLACE_MERGE, place_id=source)
        return lambda session: session.post(url, json={"target_id": target}, timeout=30)

    def archive(place_id: int) -> Call:
        url = API + V1.path(PlaceRoutes.PLACE_ARCHIVE, place_id=place_id)
        return lambda session: session.post(url, timeout=30)

    def manual_place(name: str) -> int:
        return ok(requests.post(API + V1.path(PlaceRoutes.ROOT), headers=headers, json={"name": name}, timeout=30))["id"]

    def group(name: str) -> int:
        return ok(requests.post(API + V1.path(CorpsRoutes.ROOT), headers=headers, json={"name": f"{name} {RUN}"}))["id"]

    target_place = manual_place(f"Target {RUN}")
    group_a, group_b = group("Corps A"), group("Corps B")

    for pair in range(40):
        name = f"Newtown {RUN} {pair}"
        first, second = together(new_post(f"A{RUN}{pair}a", place_text=name), new_post(f"A{RUN}{pair}b", place_text=name))
        note("A same new place_text", pair, [("posts", first), ("posts", second)], {200})
        found = place_named(name)
        if len(found) != 1:
            problems.append(("A same new place_text", pair, "places named so", len(found)))
        elif first.status_code == second.status_code == 200:
            bound = {first.json()["place"]["id"], second.json()["place"]["id"]}
            if bound != {found[0]["id"]}:
                problems.append(("A same new place_text", pair, "posts bound to", bound, found[0]["id"]))

    for pair in range(20):
        source = manual_place(f"Source B {RUN} {pair}")
        bind, merged = together(new_post(f"B{RUN}{pair}", place_id=source), merge(source, target_place))
        note("B bind vs merge", pair, [("posts", bind), ("places", merged)], {200, (409, "place_archived")})
        if bind.status_code == 200 and merged.status_code == 200:
            now = get(V1.path(PostRoutes.POST_BY_ID, post_id=bind.json()["id"]))["place"]["id"]
            if now != target_place:
                problems.append(("B bind vs merge", pair, "post stayed on the merged place", now))

    for pair in range(20):
        source = manual_place(f"Source C {RUN} {pair}")
        bind, archived = together(new_post(f"C{RUN}{pair}", place_id=source), archive(source))
        note("C bind vs archive", pair, [("posts", bind), ("places", archived)], {200, (409, "place_archived")})

    for pair in range(20):
        source = manual_place(f"Source D {RUN} {pair}")
        post_id = ok(requests.post(API + V1.path(PostRoutes.ROOT), headers=headers,
                                   json={"name": f"Post D{pair}", "code": f"D{RUN}{pair}", "place_id": target_place,
                                         "group_id": group_a}))["id"]
        moved, merged = together(
            put_post(post_id, group_id=group_b, expected_group_id=group_a, place_id=source), merge(source, target_place))
        note("D move+bind vs merge", pair, [("posts", moved), ("places", merged)],
             {200, 202, (409, "place_archived"), (422, "move_not_alone")})

    for pair in range(20):
        post_id = ok(requests.post(API + V1.path(PostRoutes.ROOT), headers=headers,
                                   json={"name": f"Post E{pair}", "code": f"E{RUN}{pair}",
                                         "place_id": target_place}))["id"]
        one, two = f"Edgeville {RUN} {pair}", f"Westville {RUN} {pair}"
        first, second = together(put_post(post_id, place_text=one), put_post(post_id, place_text=two))
        note("E two PUTs with new texts", pair, [("posts", first), ("posts", second)], {200})
        final = get(V1.path(PostRoutes.POST_BY_ID, post_id=post_id))["place"]["name"]
        if final not in (one, two):
            problems.append(("E two PUTs with new texts", pair, "final place", final))

    for key in sorted(counts, key=str):
        print(counts[key], *key)
    print("PROBLEMS:", len(problems))
    for problem in problems:
        print("  ", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
