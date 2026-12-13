"""Concurrent home moves of users on MariaDB (innodb_snapshot_isolation): the races the SQLite tests cannot run.

Not part of the pytest suite. It needs a throwaway MariaDB 11.8 and the API of the checked-out commit started
against it in the development environment (the seeded administrator logs in with certificate data in the body):

    docker run -d --name ww-home-moves -p 127.0.0.1:33117:3306 -e MARIADB_DATABASE=radio_monitoring \
        -e MARIADB_USER=radio_user -e MARIADB_PASSWORD=check_password -e MARIADB_ROOT_PASSWORD=check_root \
        mariadb:11.8 --default-time-zone=+00:00
    # MYSETTINGS_APP__ENVIRONMENT=development, MYSETTINGS_DATABASE__HOST=127.0.0.1, __PORT=33117, __NAME, __USER,
    # __PASSWORD as above, MYSETTINGS_STORAGE__UPLOAD_PATH / __TEMP_PATH in a scratch folder, then:
    venv/Scripts/python -m app.backend.cli.migrations_manager migrate
    venv/Scripts/python -m uvicorn app.main:fastapi_app --host 127.0.0.1 --port 33118
    venv/Scripts/python tests/docker/home_moves.py            # HOME_MOVES_API=http://127.0.0.1:33118 by default
    docker rm -f -v ww-home-moves

Every pair runs at once, each request on its own connection. No answer may be a 5xx (error 1020 of the snapshot
isolation shows as a 500) and the user ends with exactly one home, the one the answers allow:
  A   two moves of one user to two different groups (every second pair starts from a home post)      40 pairs
  A2  a move to a post against a move to a group                                                     20 pairs
  B   a move into a brigade against the archive of that brigade (200 or 409 scope_group_archived)    40 pairs
  C   a move into a brigade against a tree move of that brigade to the other corps                   20 pairs
  D   a move against a type change of the same user                                                  20 pairs
  E   a create at a brigade against the archive of that brigade (200 or 409 scope_group_archived)    20 pairs
  F   a create at a post against the archive of that post (200 or 409 post_archived)                 20 pairs
  G   a move to a post against the archive of that post (200 or 409 post_archived)                   20 pairs
  H   a move against the archive of a role the user holds by hand at the old home                    20 pairs
  I   a move against an archive of the user's built-in base role (409 builtin_role_not_archivable)   20 pairs
  J   a move to a group against the same base role given by hand at that group (201 or 409)          20 pairs
  K   a combined PATCH (user_type and a new home in one request) against                            3 x 20 pairs
      K1  a role given by hand to the same user at the same moment (201)
      K2  another combined PATCH of the same user, to another type and another home
      K3  a permission added to a role the user holds by hand (PUT /roles/{id}/permissions/{id})
The base role follows the home: after every pair the user holds the built-in tree role of their type exactly once,
at the home node (one_home reads /assignments), whatever the order the two requests ran in.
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
from app.backend.enums.routes import AuthRoutes, BrigadeRoutes, CorpsRoutes, PostRoutes, RoleRoutes, UserRoutes

API = os.environ.get("HOME_MOVES_API", "http://127.0.0.1:33118")
LOGIN = {
    "certificate_cn": "admin@radiomonitoring.local",
    "certificate_serial": "ABC123DEF456",
    "certificate_fingerprint": "12:34:56:78:90:AB:CD:EF:12:34:56:78:90:AB:CD:EF:12:34:56:78",
}
RUN = str(int(time.time()))[-6:]
Home = Tuple[Optional[int], Optional[int]]      # (post_id, home_group_id)
Call = Callable[[requests.Session], requests.Response]

problems: List[tuple] = []
counts: Counter[tuple] = collections.Counter()
headers: dict = {}


def ok(response: requests.Response) -> dict:
    assert response.status_code in (200, 201), (response.request.method, response.url, response.status_code, response.text)
    return response.json()


def user_url(user_id: int) -> str:
    return API + V1.path(UserRoutes.USER_BY_ID, user_id=user_id)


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


def one_home(scenario: str, pair: int, user_id: int, allowed: Set[Home]) -> None:
    body = ok(requests.get(user_url(user_id), headers=headers, timeout=10))
    got = (body["post_id"], body["home_group_id"])
    if got not in allowed:
        problems.append((scenario, pair, "final home", got, sorted(allowed, key=str)))
    # The base role of the type (viewer, operator and analyst: the built-in role of the same name) once, at the
    # home; a type whose base role acts at the root (system_administrator: administrator) once, at the root
    home = {"kind": "post", "id": got[0]} if got[0] is not None else {"kind": "group", "id": got[1]}
    expected = ("administrator", {"kind": "root", "id": None}) if body["user_type"] == "system_administrator" \
        else (body["user_type"], home)
    rows = ok(requests.get(API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user_id), headers=headers, timeout=10))
    builtin = [(row["role"]["name"], {"kind": row["scope"]["kind"], "id": row["scope"]["id"]})
               for row in rows if row["role"]["is_builtin"]]
    if builtin != [expected]:
        problems.append((scenario, pair, "base role", builtin, expected))


def main() -> int:
    token = requests.post(API + V1.path(AuthRoutes.LOGIN), json=LOGIN, timeout=10)
    assert token.status_code == 200, token.text
    headers["Authorization"] = f"Bearer {token.json()['access_token']}"

    def corps(n: int) -> int:
        return ok(requests.post(API + V1.path(CorpsRoutes.ROOT), headers=headers, json={"name": f"Corps {RUN}-{n}"}))["id"]

    def brigade(name: str, corps_id: int) -> int:
        return ok(requests.post(API + V1.path(BrigadeRoutes.ROOT), headers=headers,
                                json={"name": f"Brigade {RUN}-{name}", "corps_id": corps_id}))["id"]

    def post(name: str) -> int:
        return ok(requests.post(API + V1.path(PostRoutes.ROOT), headers=headers,
                                json={"name": f"Post {RUN} {name}", "code": f"P{RUN}{name}", "place_text": f"Place {RUN}"}))["id"]

    def new_user(name: str, **home: int) -> Call:
        form = {"username": f"{name}_{RUN}", "username_alias": "New", "user_type": "viewer",
                **{field: str(value) for field, value in home.items()}}
        return lambda session: session.post(API + V1.path(UserRoutes.ROOT), data=form, timeout=30)

    def archive_brigade(brigade_id: int) -> Call:
        url = API + V1.path(BrigadeRoutes.BRIGADE_ARCHIVE, brigade_id=brigade_id)
        return lambda session: session.post(url, timeout=30)

    def archive_post(post_id: int) -> Call:
        url = API + V1.path(PostRoutes.POST_ARCHIVE, post_id=post_id)
        return lambda session: session.post(url, timeout=30)

    g1, g2 = corps(1), corps(2)
    home_post = post("h")
    created = ok(requests.post(API + V1.path(UserRoutes.ROOT), headers=headers,
                               data={"username": f"staff_{RUN}", "username_alias": "Staff", "user_type": "operator",
                                     "home_group_id": str(g1)}))
    user_id = created["id"]
    assert (created["post_id"], created["home_group_id"]) == (None, g1), created

    def move(**form: object) -> Call:
        data = {field: str(value) for field, value in form.items()}
        return lambda session: session.patch(user_url(user_id), data=data, timeout=30)

    def settle(**form: int) -> None:
        ok(requests.patch(user_url(user_id), headers=headers, data={field: str(value) for field, value in form.items()}))

    for pair in range(40):
        if pair % 2:
            settle(post_id=home_post)
        first, second = together(move(home_group_id=g1), move(home_group_id=g2))
        note("A two groups", pair, [("users", first), ("users", second)], {200})
        one_home("A two groups", pair, user_id, {(None, g1), (None, g2)})

    for pair in range(20):
        first, second = together(move(post_id=home_post), move(home_group_id=g1 if pair % 2 else g2))
        note("A2 post vs group", pair, [("users", first), ("users", second)], {200})
        one_home("A2 post vs group", pair, user_id, {(home_post, None), (None, g1), (None, g2)})

    for pair in range(40):
        settle(home_group_id=g1)
        target = brigade(f"b{pair}", g1)
        moved, archived = together(move(home_group_id=target), archive_brigade(target))
        note("B move vs group archive", pair, [("users", moved), ("brigades", archived)], {200, (409, "scope_group_archived")})
        one_home("B move vs group archive", pair, user_id, {(None, target)} if moved.status_code == 200 else {(None, g1)})

    for pair in range(20):
        target = brigade(f"c{pair}", g1)
        url = API + V1.path(BrigadeRoutes.BRIGADE_BY_ID, brigade_id=target)
        moved, tree_move = together(
            move(home_group_id=target),
            lambda session, url=url: session.patch(url, json={"corps_id": g2, "expected_corps_id": g1}, timeout=30))
        note("C move vs tree move", pair, [("users", moved), ("brigades", tree_move)], {200})
        one_home("C move vs tree move", pair, user_id, {(None, target)})

    for pair in range(20):
        moved, typed = together(move(home_group_id=g1 if pair % 2 else g2),
                                move(user_type="analyst" if pair % 2 else "operator"))
        note("D move vs type change", pair, [("users", moved), ("users", typed)], {200})
        one_home("D move vs type change", pair, user_id, {(None, g1), (None, g2)})

    for pair in range(20):
        target = brigade(f"e{pair}", g2)
        made, archived = together(new_user(f"atgroup{pair}", home_group_id=target), archive_brigade(target))
        note("E create vs group archive", pair, [("users", made), ("brigades", archived)], {200, (409, "scope_group_archived")})

    for pair in range(20):
        target = post(f"f{pair}")
        made, archived = together(new_user(f"atpost{pair}", post_id=target), archive_post(target))
        note("F create vs post archive", pair, [("users", made), ("posts", archived)], {200, (409, "post_archived")})

    for pair in range(20):
        settle(home_group_id=g1)
        target = post(f"g{pair}")
        moved, archived = together(move(post_id=target), archive_post(target))
        note("G move vs post archive", pair, [("users", moved), ("posts", archived)], {200, (409, "post_archived")})
        one_home("G move vs post archive", pair, user_id, {(target, None)} if moved.status_code == 200 else {(None, g1)})

    settle(user_type="operator")
    assignments = API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user_id)
    for pair in range(20):
        settle(home_group_id=g1)
        role = ok(requests.post(API + V1.path(RoleRoutes.ROOT), headers=headers,
                                json={"name": f"hand_{RUN}_{pair}", "display_name": f"By hand {pair}", "kind": "tree"}))["id"]
        ok(requests.post(assignments, headers=headers, json={"role_id": role, "scope": {"kind": "group", "id": g1}}))
        archive = API + V1.path(RoleRoutes.ROLE_ARCHIVE, role_id=role)
        moved, archived = together(move(home_group_id=g2), lambda session, url=archive: session.post(url, timeout=30))
        note("H move vs role archive", pair, [("users", moved), ("roles", archived)], {200})
        one_home("H move vs role archive", pair, user_id, {(None, g2)})

    roles = ok(requests.get(API + V1.path(RoleRoutes.ROOT), headers=headers, timeout=10))
    (base_role,) = [role["id"] for role in roles if role["builtin_key"] == "operator"]
    archive = API + V1.path(RoleRoutes.ROLE_ARCHIVE, role_id=base_role)
    for pair in range(20):
        moved, archived = together(move(home_group_id=g1 if pair % 2 else g2),
                                   lambda session: session.post(archive, timeout=30))
        note("I move vs base role archive", pair, [("users", moved)], {200})
        note("I move vs base role archive", pair, [("roles", archived)], {(409, "builtin_role_not_archivable")})
        one_home("I move vs base role archive", pair, user_id, {(None, g1 if pair % 2 else g2)})

    for pair in range(20):
        settle(post_id=home_post)
        target = brigade(f"j{pair}", g1)
        body = {"role_id": base_role, "scope": {"kind": "group", "id": target}}
        moved, given = together(move(home_group_id=target),
                                lambda session, body=body: session.post(assignments, json=body, timeout=30))
        note("J move vs the base role by hand", pair, [("users", moved)], {200})
        note("J move vs the base role by hand", pair, [("assignments", given)], {201, (409, "assignment_exists")})
        one_home("J move vs the base role by hand", pair, user_id, {(None, target)})

    # K: the type and the home in one request (the type change runs first, the base role of the new type moves)
    def hand_role(name: str) -> int:
        return ok(requests.post(API + V1.path(RoleRoutes.ROOT), headers=headers,
                                json={"name": f"{name}_{RUN}", "display_name": f"By hand {name}", "kind": "tree"}))["id"]

    def final_type(scenario: str, pair: int, allowed: Set[str]) -> None:
        got = ok(requests.get(user_url(user_id), headers=headers, timeout=10))["user_type"]
        if got not in allowed:
            problems.append((scenario, pair, "final type", got, sorted(allowed)))

    types = ("analyst", "viewer", "operator")
    homes = ({"home_group_id": g1}, {"post_id": home_post}, {"home_group_id": g2})
    permissions = ok(requests.get(API + V1.path(RoleRoutes.ALL_PERMISSIONS), headers=headers, timeout=10))
    (post_view,) = [row["id"] for row in permissions if row["name"] == "post.view"]
    settle(user_type="operator", home_group_id=g2)

    for pair in range(20):
        new_type, new_home = types[pair % 3], homes[pair % 3]
        body = {"role_id": hand_role(f"k1_{pair}"), "scope": {"kind": "group", "id": g1}}
        both, given = together(move(user_type=new_type, **new_home),
                               lambda session, body=body: session.post(assignments, json=body, timeout=30))
        note("K1 type+home vs a role by hand", pair, [("users", both)], {200})
        note("K1 type+home vs a role by hand", pair, [("assignments", given)], {201})
        final_type("K1 type+home vs a role by hand", pair, {new_type})
        one_home("K1 type+home vs a role by hand", pair, user_id,
                 {(new_home.get("post_id"), new_home.get("home_group_id"))})

    for pair in range(20):
        first_type, first_home = types[pair % 3], homes[pair % 3]
        second_type, second_home = types[(pair + 1) % 3], homes[(pair + 2) % 3]
        first, second = together(move(user_type=first_type, **first_home), move(user_type=second_type, **second_home))
        note("K2 two type+home", pair, [("users", first), ("users", second)], {200})
        final_type("K2 two type+home", pair, {first_type, second_type})
        one_home("K2 two type+home", pair, user_id,
                 {(home.get("post_id"), home.get("home_group_id")) for home in (first_home, second_home)})

    for pair in range(20):
        new_type, new_home = types[pair % 3], homes[(pair + 1) % 3]
        role = hand_role(f"k3_{pair}")
        ok(requests.post(assignments, headers=headers, json={"role_id": role, "scope": {"kind": "group", "id": g1}}))
        edit = API + V1.path(RoleRoutes.ROLE_PERMISSION_BY_ID, role_id=role, permission_id=post_view)
        both, edited = together(move(user_type=new_type, **new_home),
                                lambda session, url=edit: session.put(url, timeout=30))
        note("K3 type+home vs a role edit", pair, [("users", both), ("roles", edited)], {200})
        final_type("K3 type+home vs a role edit", pair, {new_type})
        one_home("K3 type+home vs a role edit", pair, user_id,
                 {(new_home.get("post_id"), new_home.get("home_group_id"))})

    for key in sorted(counts, key=str):
        print(counts[key], *key)
    print("PROBLEMS:", len(problems))
    for problem in problems:
        print("  ", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
