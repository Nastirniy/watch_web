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
  F  the match-posts bind (services/places/matcher.bind_post, in this process, the database of the API's
     settings: MYSETTINGS_* in the environment) against a merge or an archive of the place: no error, and the
     post is never left bound to the archived source                                                          20 pairs
  G  a PUT with group_id and a new place_text against a POST /places of the same name (the PUT retries once after
     place_name_taken, the move included): 200 or 202, never a 5xx; the post is bound to the one place of that name
                                                                                                              20 pairs
  H  PATCH of a place moving it under a parent with a lower id against a merge of it into that parent (place rows
     are locked in id order by both: no 500/503)                                                              20 pairs
  I  two PATCH renames of different places to the same name (one 200, one 409 place_name_taken)               20 pairs
Exit 0 when nothing is wrong; the counts per scenario, method, resource, status and code are printed.
"""
from __future__ import annotations

import asyncio
import collections
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Counter, Iterable, List, Optional, Set, Tuple, Union

import requests
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.backend.api.v1 import V1  # paths from the route enums, CLAUDE.md
from app.backend.enums.routes import AuthRoutes, CorpsRoutes, PlaceRoutes, PostRoutes

API = os.environ.get("PLACES_RACES_API", "http://127.0.0.1:33118")
# A live server: PLACES_RACES_TOKEN is an access token the caller got through nginx with a client certificate (the
# login below is the development one), PLACES_RACES_SKIP=F leaves out what writes to the database itself
TOKEN = os.environ.get("PLACES_RACES_TOKEN")
SKIP = set(filter(None, os.environ.get("PLACES_RACES_SKIP", "").split(",")))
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


async def fresh_session_maker() -> async_sessionmaker[AsyncSession]:
    """A session maker on the engine of this event loop (get_session_maker caches one across loops; every run here is
    its own asyncio.run and close_db disposes the engine)"""
    from app.backend.database import get_engine

    return async_sessionmaker(await get_engine(), class_=AsyncSession, expire_on_commit=False)


def unbind(post_id: int) -> None:
    """A post as it was before places (place_id null): the API refuses to make one, the scratch database allows it"""
    from sqlalchemy import text

    from app.backend.database import close_db

    async def run() -> None:
        session_maker = await fresh_session_maker()
        try:
            async with session_maker() as session:
                await session.exec(text(f"UPDATE posts SET place_id = NULL WHERE id = {int(post_id)}"))
                await session.commit()
        finally:
            await close_db()

    asyncio.run(run())


def bind_and(post_id: int, place_id: int, racer: Call) -> Tuple[Union[bool, BaseException], requests.Response]:
    """bind_post of the matcher and the racer request at once: (True or False or the exception, the racer's answer)"""
    from app.backend.database import close_db
    from app.backend.services.places.matcher import MatchStatus, PostMatch, bind_post

    match = PostMatch(post_id, "p", "c", "r", "c", MatchStatus.MATCHED, place_id, 1)
    barrier = threading.Barrier(2)

    async def run() -> bool:
        session_maker = await fresh_session_maker()
        try:
            barrier.wait()
            return await bind_post(session_maker, match)
        finally:
            await close_db()

    def request() -> requests.Response:
        with requests.Session() as session:
            session.headers.update(headers)
            barrier.wait()
            return racer(session)

    with ThreadPoolExecutor(max_workers=2) as pool:
        binding = pool.submit(lambda: asyncio.run(run()))
        asking = pool.submit(request)
        raised = binding.exception()      # an error of the bind (1020, 1213) is the finding, not a crash
        return (raised if raised is not None else binding.result()), asking.result()


def main() -> int:
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    else:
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

    for pair in range(0 if "F" in SKIP else 20):
        source = manual_place(f"Source F {RUN} {pair}")
        post_id = ok(requests.post(API + V1.path(PostRoutes.ROOT), headers=headers,
                                   json={"name": f"Post F{pair}", "code": f"F{RUN}{pair}", "place_id": source}))["id"]
        unbind(post_id)
        racer = merge(source, target_place) if pair % 2 else archive(source)
        bound, answer = bind_and(post_id, source, racer)
        scenario = "F match-posts bind vs " + ("merge" if pair % 2 else "archive")
        note(scenario, pair, [("places", answer)], {200, (409, "place_archived")})
        if isinstance(bound, BaseException):
            problems.append((scenario, pair, "bind raised", repr(bound)[:300]))
            continue
        now = get(V1.path(PostRoutes.POST_BY_ID, post_id=post_id))["place"]
        placed = now["id"] if now else None
        if not bound and placed is not None:
            problems.append((scenario, pair, "bind refused but the post has a place", placed))
        if bound and answer.status_code == 200 and pair % 2 and placed != target_place:
            problems.append((scenario, pair, "merged place still holds the post", placed))

    def create_place(name: str) -> Call:
        url = API + V1.path(PlaceRoutes.ROOT)
        return lambda session: session.post(url, json={"name": name}, timeout=30)

    for pair in range(20):
        name = f"Raceville {RUN} {pair}"
        post_id = ok(requests.post(API + V1.path(PostRoutes.ROOT), headers=headers,
                                   json={"name": f"Post G{pair}", "code": f"G{RUN}{pair}", "place_id": target_place,
                                         "group_id": group_a}))["id"]
        moved, created = together(
            put_post(post_id, group_id=group_b, expected_group_id=group_a, place_text=name), create_place(name))
        note("G move+new place_text vs create", pair, [("posts", moved), ("places", created)],
             {200, 201, 202, (409, "place_name_taken")})
        found = place_named(name)
        if len(found) != 1:
            problems.append(("G move+new place_text vs create", pair, "places named so", len(found)))
        elif moved.status_code == 200:
            now = get(V1.path(PostRoutes.POST_BY_ID, post_id=post_id))
            if now["place"]["id"] != found[0]["id"] or now["group_id"] != group_b:
                problems.append(("G move+new place_text vs create", pair, "post is at", now["place"], now["group_id"]))

    def patch_place(place_id: int, **fields: object) -> Call:
        url = API + V1.path(PlaceRoutes.PLACE_BY_ID, place_id=place_id)
        return lambda session: session.patch(url, json=fields, timeout=30)

    for pair in range(20):
        parent = manual_place(f"Parent H {RUN} {pair}")
        child = manual_place(f"Child H {RUN} {pair}")
        patched, merged = together(patch_place(child, parent_id=parent), merge(child, parent))
        note("H move under lower parent vs merge", pair, [("places", patched), ("places", merged)],
             {200, 404, 409, (422, "validation_error")})

    for pair in range(20):
        first_id, second_id = manual_place(f"Left I {RUN} {pair}"), manual_place(f"Right I {RUN} {pair}")
        name = f"Same I {RUN} {pair}"
        one, two = together(patch_place(first_id, name=name), patch_place(second_id, name=name))
        note("I two renames to one name", pair, [("places", one), ("places", two)], {200, (409, "place_name_taken")})
        if sorted([one.status_code, two.status_code]) != [200, 409]:
            problems.append(("I two renames to one name", pair, "statuses", one.status_code, two.status_code))

    for key in sorted(counts, key=str):
        print(counts[key], *key)
    print("PROBLEMS:", len(problems))
    for problem in problems:
        print("  ", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
