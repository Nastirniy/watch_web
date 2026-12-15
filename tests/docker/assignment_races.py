"""Concurrent grants of tree roles on MariaDB (innodb_snapshot_isolation): the races the SQLite tests cannot run.

Not part of the pytest suite. Same setup as tests/docker/home_moves.py (a throwaway MariaDB 11.8, the API of the
checked-out commit started against it in development, the seeded administrator logs in with certificate data):

    ASSIGNMENT_RACES_API=http://127.0.0.1:33118 venv/Scripts/python tests/docker/assignment_races.py [scenarios]

Every pair runs at once, each request on its own connection. No answer may be a 5xx (error 1020 of the snapshot
isolation shows as a 500, a deadlock 1213 as a 503 database_conflict). One role made by the run (no permissions) is
given by hand to one user (type operator, home a corps), then taken back after the pair:
  A  the role at a corps and at a post of another corps at once (both 201)
  B  the role at one corps twice at once (one 201, one 409 assignment_exists)
  C  the role at a corps against the delete of another assignment of the user (201 and 204)
  D  the role at a corps against a home move of the user (PATCH /users/{id} home_group_id: 201 and 200)
  E  the role at a post against a move of that post to another corps (PUT /posts/{id} group_id with
     expected_group_id: 201 and 200)
  F  the role at a new post against the archive of that post (201 or 404 post_not_found; 200)
The user ends each pair with exactly the assignments of the role the answers allow.

Background (on by default, --quiet turns it off): while the pairs run, other threads do what a busy server does next
to them, on other users and posts of the same run: home moves of other users made after the grantee (the base role
moves: role_assignments rows of the users after the grantee are deleted and inserted), the run role given to and
taken from those users, and moves of other posts between the same corps. A 5xx there is a problem too.

ASSIGNMENT_RACES_PAIRS (100) pairs per scenario; scenarios by letter on the command line (all by default).
Exit 0 when nothing is wrong; the counts per scenario, method, resource, status and code are printed.
"""
from __future__ import annotations

import collections
import itertools
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Counter, Dict, Iterable, List, Optional, Set, Tuple

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.backend.api.v1 import V1  # paths from the route enums, CLAUDE.md
from app.backend.enums.routes import AuthRoutes, CorpsRoutes, PostRoutes, RoleRoutes, UserRoutes

API = os.environ.get("ASSIGNMENT_RACES_API", "http://127.0.0.1:33118")
PAIRS = int(os.environ.get("ASSIGNMENT_RACES_PAIRS", "100"))
LOGIN = {
    "certificate_cn": "admin@radiomonitoring.local",
    "certificate_serial": "ABC123DEF456",
    "certificate_fingerprint": "12:34:56:78:90:AB:CD:EF:12:34:56:78:90:AB:CD:EF:12:34:56:78",
}
RUN = str(int(time.time()))[-6:]
Call = Callable[[requests.Session], requests.Response]
Scope = Tuple[str, Optional[int]]

problems: List[tuple] = []
counts: Counter[tuple] = collections.Counter()
headers: dict = {}
lock = threading.Lock()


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


def alone(call: Call) -> requests.Response:
    """One call on a connection of its own"""
    with requests.Session() as session:
        session.headers.update(headers)
        return call(session)


def code_of(response: requests.Response) -> str:
    return response.json().get("code", "") if response.status_code >= 400 else ""


def note(scenario: str, pair: int, responses: Iterable[Tuple[str, requests.Response]], allowed: Set[object]) -> None:
    for resource, response in responses:
        code = code_of(response)
        with lock:
            counts[(scenario, response.request.method, resource, response.status_code, code)] += 1
            if response.status_code not in allowed and (response.status_code, code) not in allowed:
                problems.append((scenario, pair, response.request.method, resource, response.status_code,
                                 response.text[:300]))


def main(letters: str, background: bool) -> int:
    token = requests.post(API + V1.path(AuthRoutes.LOGIN), json=LOGIN, timeout=10)
    assert token.status_code == 200, token.text
    headers["Authorization"] = f"Bearer {token.json()['access_token']}"

    def corps(n: int) -> int:
        return ok(requests.post(API + V1.path(CorpsRoutes.ROOT), headers=headers,
                                json={"name": f"Corps {RUN}-{n}"}, timeout=30))["id"]

    def post(name: str, group_id: int) -> int:
        return ok(requests.post(API + V1.path(PostRoutes.ROOT), headers=headers, timeout=30,
                                json={"name": f"Post {RUN} {name}", "code": f"P{RUN}{name}", "group_id": group_id,
                                      "place_text": f"Place {RUN}"}))["id"]

    def new_user(name: str, group_id: int) -> int:
        return ok(requests.post(API + V1.path(UserRoutes.ROOT), headers=headers, timeout=30,
                                data={"username": f"{name}_{RUN}", "username_alias": name.title(),
                                      "user_type": "operator", "home_group_id": str(group_id)}))["id"]

    g1, g2, g3, g4 = corps(1), corps(2), corps(3), corps(4)
    target_post = post("t", g3)
    user_id = new_user("grantee", g1)   # made before the users of the background: the lower id
    role = ok(requests.post(API + V1.path(RoleRoutes.ROOT), headers=headers, timeout=30,
                            json={"name": f"hand_{RUN}", "display_name": f"By hand {RUN}", "kind": "tree"}))["id"]
    assignments = API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user_id)

    def grant(scope: Scope, user: int = user_id) -> Call:
        body = {"role_id": role, "scope": {"kind": scope[0], "id": scope[1]}}
        url = API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user)
        return lambda session: session.post(url, json=body, timeout=60)

    def revoke(assignment_id: int, user: int = user_id) -> Call:
        url = API + V1.path(UserRoutes.USER_ASSIGNMENT_BY_ID, user_id=user, assignment_id=assignment_id)
        return lambda session: session.delete(url, timeout=60)

    def held() -> Dict[Scope, int]:
        """The assignments of the run role the grantee holds: scope -> assignment id"""
        rows = ok(requests.get(assignments, headers=headers, timeout=30))
        return {(row["scope"]["kind"], row["scope"]["id"]): row["id"] for row in rows if row["role"]["id"] == role}

    def expect(scenario: str, pair: int, allowed: Set[Scope]) -> None:
        got = held()
        if set(got) != allowed:
            problems.append((scenario, pair, "final assignments", sorted(got, key=str), sorted(allowed, key=str)))
        for assignment_id in got.values():
            response = requests.delete(API + V1.path(UserRoutes.USER_ASSIGNMENT_BY_ID, user_id=user_id,
                                                      assignment_id=assignment_id), headers=headers, timeout=60)
            note(scenario, pair, [("assignments (after the pair)", response)], {204})

    # ---------------------------------------------------------------- the background
    stop = threading.Event()
    bg_users = [new_user(f"neighbour{n}", g1) for n in range(4)] if background else []
    bg_posts = [post(f"bg{n}", g2) for n in range(3)] if background else []

    def busy(name: str, steps: Callable[[requests.Session, int], Optional[Tuple[str, requests.Response]]]) -> None:
        with requests.Session() as session:
            session.headers.update(headers)
            for step in itertools.count():
                if stop.is_set():
                    return
                done = steps(session, step)
                if done is not None:
                    resource, response = done
                    note(f"bg {name}", step, [(resource, response)], {200, 201, 204, 202,
                                                                       (409, "assignment_exists")})

    def home_moves(session: requests.Session, step: int) -> Tuple[str, requests.Response]:
        user = bg_users[step % len(bg_users)]
        target = (g1, g3, g4)[step % 3]
        return "users", session.patch(API + V1.path(UserRoutes.USER_BY_ID, user_id=user),
                                      data={"home_group_id": str(target)}, timeout=60)

    given: Dict[int, int] = {}

    def neighbour_grants(session: requests.Session, step: int) -> Tuple[str, requests.Response]:
        user = bg_users[(step // 2) % len(bg_users)]
        if user in given:
            return "assignments", revoke(given.pop(user), user)(session)
        response = grant(("group", (g2, g4)[step % 2]), user)(session)
        if response.status_code == 201:
            given[user] = response.json()["id"]
        return "assignments", response

    places: Dict[int, int] = {post_id: g2 for post_id in bg_posts}

    def post_moves(session: requests.Session, step: int) -> Tuple[str, requests.Response]:
        post_id = bg_posts[step % len(bg_posts)]
        new = g4 if places[post_id] == g2 else g2
        response = session.put(API + V1.path(PostRoutes.POST_BY_ID, post_id=post_id), timeout=60,
                               json={"group_id": new, "expected_group_id": places[post_id]})
        if response.status_code == 200:
            places[post_id] = new
        return "posts", response

    workers = [threading.Thread(target=busy, args=(name, steps), daemon=True)
               for name, steps in (("home moves", home_moves), ("neighbour grants", neighbour_grants),
                                   ("post moves", post_moves))] if background else []
    for worker in workers:
        worker.start()

    # ---------------------------------------------------------------- the scenarios
    def move_home(group_id: int) -> Call:
        url = API + V1.path(UserRoutes.USER_BY_ID, user_id=user_id)
        return lambda session: session.patch(url, data={"home_group_id": str(group_id)}, timeout=60)

    try:
        if "A" in letters:
            for pair in range(PAIRS):
                first, second = together(grant(("group", g2)), grant(("post", target_post)))
                note("A two nodes", pair, [("assignments", first), ("assignments", second)], {201})
                expect("A two nodes", pair, {("group", g2), ("post", target_post)})

        if "B" in letters:
            for pair in range(PAIRS):
                first, second = together(grant(("group", g2)), grant(("group", g2)))
                note("B one node twice", pair, [("assignments", first), ("assignments", second)],
                     {201, (409, "assignment_exists")})
                if sorted((first.status_code, second.status_code)) != [201, 409]:
                    problems.append(("B one node twice", pair, "answers", first.status_code, second.status_code))
                expect("B one node twice", pair, {("group", g2)})

        if "C" in letters:
            for pair in range(PAIRS):
                first = alone(grant(("post", target_post)))
                note("C grant vs delete (the assignment to delete)", pair, [("assignments", first)], {201})
                if first.status_code != 201:
                    expect("C grant vs delete (the assignment to delete)", pair, set())
                    continue
                given_now, removed = together(grant(("group", g2)), revoke(first.json()["id"]))
                note("C grant vs delete", pair, [("assignments", given_now)], {201})
                note("C grant vs delete", pair, [("assignments", removed)], {204})
                expect("C grant vs delete", pair, {("group", g2)})

        if "D" in letters:
            for pair in range(PAIRS):
                given_now, moved = together(grant(("group", g2)), move_home(g3 if pair % 2 else g1))
                note("D grant vs home move", pair, [("assignments", given_now)], {201})
                note("D grant vs home move", pair, [("users", moved)], {200})
                expect("D grant vs home move", pair, {("group", g2)})

        if "E" in letters:
            where = ok(requests.get(API + V1.path(PostRoutes.POST_BY_ID, post_id=target_post), headers=headers,
                                    timeout=30))["group_id"]
            for pair in range(PAIRS):
                new = g4 if where == g3 else g3
                url = API + V1.path(PostRoutes.POST_BY_ID, post_id=target_post)
                body = {"group_id": new, "expected_group_id": where}
                given_now, moved = together(grant(("post", target_post)),
                                            lambda session, url=url, body=body: session.put(url, json=body, timeout=60))
                note("E grant vs post move", pair, [("assignments", given_now)], {201})
                note("E grant vs post move", pair, [("posts", moved)], {200})
                if moved.status_code == 200:
                    where = new
                expect("E grant vs post move", pair, {("post", target_post)})

        if "F" in letters:
            for pair in range(PAIRS):
                target = post(f"f{pair}", g3)
                url = API + V1.path(PostRoutes.POST_ARCHIVE, post_id=target)
                given_now, archived = together(grant(("post", target)),
                                               lambda session, url=url: session.post(url, timeout=60))
                note("F grant vs post archive", pair, [("assignments", given_now)], {201, (404, "post_not_found")})
                note("F grant vs post archive", pair, [("posts", archived)], {200})
                expect("F grant vs post archive", pair,
                       {("post", target)} if given_now.status_code == 201 else set())
    finally:
        stop.set()
        for worker in workers:
            worker.join()

    for key in sorted(counts, key=str):
        print(counts[key], *key)
    print("PROBLEMS:", len(problems))
    for problem in problems:
        print("  ", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    arguments = [argument for argument in sys.argv[1:] if not argument.startswith("--")]
    sys.exit(main("".join(arguments).upper() or "ABCDEF", "--quiet" not in sys.argv))
