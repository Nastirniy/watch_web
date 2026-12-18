"""python -m app.backend.cli.base_roles --apply against concurrent home moves and role grants, on MariaDB
(innodb_snapshot_isolation): the races the SQLite tests cannot run.

Not part of the pytest suite. It needs a throwaway MariaDB 11.8 (give the container `--cpus 4`) and the API of the
checked-out commit started against it in the development environment, as in tests/docker/home_moves.py (same
container recipe; port 33171 for the database and 33172 for the API here):

    docker run -d --name ww-base-roles --cpus 4 -p 127.0.0.1:33171:3306 -e MARIADB_DATABASE=radio_monitoring \
        -e MARIADB_USER=radio_user -e MARIADB_PASSWORD=check_password -e MARIADB_ROOT_PASSWORD=check_root \
        mariadb:11.8 --default-time-zone=+00:00
    # MYSETTINGS_APP__ENVIRONMENT=development, MYSETTINGS_DATABASE__HOST=127.0.0.1, __PORT=33171, __NAME, __USER,
    # __PASSWORD as above, MYSETTINGS_STORAGE__UPLOAD_PATH / __TEMP_PATH in a scratch folder, then:
    venv/Scripts/python -m app.backend.cli.migrations_manager migrate
    venv/Scripts/python -m uvicorn app.main:fastapi_app --host 127.0.0.1 --port 33172
    venv/Scripts/python tests/docker/base_roles.py            # BASE_ROLES_API=http://127.0.0.1:33172 by default
    docker rm -f -v ww-base-roles

The script runs the tool as a subprocess with its own environment (the same MYSETTINGS_* variables). Users are made
through the API and put "away" with the assignment routes: the operator base role held at one other node (a corps:
the earlier home), at two other nodes, or nowhere (a role by hand keeps one assignment). Then:
  1  a dry run: one line per user, nothing written (the assignments are the same afterwards)
  2  --apply while a thread moves the home of half of the users (PATCH post_id) and another grants a role by hand to
     the same users: no 5xx answer, no traceback, exit 0
     and a third one gives the base role at the home of every third user itself (201 or 409 assignment_exists)
  3  --apply again (a user moved after the list was read is skipped, the next run fixes it), then once more: the
     third run finds nothing
Every user ends holding the built-in operator role exactly once at the home they have, no other base role row at a
node of the earlier homes except the two-nodes group, which keeps both, and the users whose own grant at the home came first. Exit 0 when nothing is wrong.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.backend.api.v1 import V1  # paths from the route enums, CLAUDE.md
from app.backend.enums.routes import AuthRoutes, CorpsRoutes, PostRoutes, RoleRoutes, UserRoutes

ROOT = Path(__file__).resolve().parents[2]
API = os.environ.get("BASE_ROLES_API", "http://127.0.0.1:33172")
LOGIN = {
    "certificate_cn": "admin@radiomonitoring.local",
    "certificate_serial": "ABC123DEF456",
    "certificate_fingerprint": "12:34:56:78:90:AB:CD:EF:12:34:56:78:90:AB:CD:EF:12:34:56:78",
}
RUN = str(int(time.time()))[-6:]
PYTHON = os.environ.get("BASE_ROLES_PYTHON", sys.executable)
ONE, TWO, NOWHERE = (int(os.environ.get("BASE_ROLES_SCALE", "1")) * n for n in (8, 4, 4))   # users per kind of "away"

headers: dict = {}
problems: List[tuple] = []
statuses: List[int] = []
home_granted: set = set()       # users whose own grant at the home won against the tool (201)


def ok(response: requests.Response) -> dict:
    assert response.status_code in (200, 201, 204), (response.request.method, response.url, response.status_code, response.text)
    return response.json() if response.content else {}


def assignments(user_id: int) -> list:
    return ok(requests.get(API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user_id), headers=headers, timeout=15))


def snapshot(user_ids: List[int]) -> dict:
    return {user_id: sorted((row["role"]["name"], row["scope"]["kind"], row["scope"]["id"]) for row in assignments(user_id))
            for user_id in user_ids}


def tool(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run([PYTHON, "-m", "app.backend.cli.base_roles", *arguments], cwd=ROOT, capture_output=True,
                          text=True, encoding="utf-8", timeout=600)


def main() -> int:
    token = requests.post(API + V1.path(AuthRoutes.LOGIN), json=LOGIN, timeout=15)
    assert token.status_code == 200, token.text
    headers["Authorization"] = f"Bearer {token.json()['access_token']}"

    def create(path: str, body: dict) -> int:
        return ok(requests.post(API + path, headers=headers, json=body, timeout=15))["id"]

    corps = [create(V1.path(CorpsRoutes.ROOT), {"name": f"Corps {RUN}-{n}"}) for n in (1, 2)]
    posts = [create(V1.path(PostRoutes.ROOT), {"name": f"Post {RUN} {n}", "code": f"B{RUN}{n}", "place_text": f"Place {RUN}"})
             for n in range(ONE + TWO + NOWHERE + 3)]
    hand = create(V1.path(RoleRoutes.ROOT), {"name": f"by_hand_{RUN}", "display_name": "By hand", "kind": "tree"})
    users: List[int] = []
    kinds: dict = {}
    operator_role: Optional[int] = None
    for index in range(ONE + TWO + NOWHERE):
        kind = "one" if index < ONE else "two" if index < ONE + TWO else "nowhere"
        made = ok(requests.post(API + V1.path(UserRoutes.ROOT), headers=headers, timeout=15, data={
            "username": f"away{index}_{RUN}", "username_alias": "Away", "user_type": "operator", "post_id": str(posts[index])}))
        user_id = made["id"]
        (base,) = assignments(user_id)
        operator_role = base["role"]["id"]
        url = API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user_id)
        extra = {"one": [corps[0]], "two": corps, "nowhere": []}[kind]
        for corps_id in extra:
            ok(requests.post(url, headers=headers, json={"role_id": operator_role, "scope": {"kind": "group", "id": corps_id}}, timeout=15))
        if kind == "nowhere":
            ok(requests.post(url, headers=headers, json={"role_id": hand, "scope": {"kind": "group", "id": corps[1]}}, timeout=15))
        ok(requests.delete(API + V1.path(UserRoutes.USER_ASSIGNMENT_BY_ID, user_id=user_id, assignment_id=base["id"]),
                           headers=headers, timeout=15))
        users.append(user_id)
        kinds[user_id] = kind
    assert operator_role is not None

    before = snapshot(users)
    dry = tool()
    assert dry.returncode == 0, dry.stderr
    lines = [line for line in dry.stdout.splitlines() if line.startswith("user ")]
    if len(lines) != len(users):
        problems.append(("dry run", len(lines), len(users), dry.stdout[-500:]))
    if snapshot(users) != before:
        problems.append(("dry run wrote something",))
    print(dry.stdout.splitlines()[-1])

    # 2: apply while homes move and roles are given by hand
    movers = users[::2]
    final_post = {user_id: posts[index] for index, user_id in enumerate(users)}

    def record(response: requests.Response, what: str) -> None:
        statuses.append(response.status_code)
        if response.status_code >= 500:
            problems.append((what, response.status_code, response.text[:300]))

    def move_homes() -> None:
        with requests.Session() as session:
            session.headers.update(headers)
            for number, user_id in enumerate(movers):
                target = posts[ONE + TWO + NOWHERE + number % 3]
                response = session.patch(API + V1.path(UserRoutes.USER_BY_ID, user_id=user_id), data={"post_id": str(target)}, timeout=60)
                record(response, f"move {user_id}")
                if response.status_code == 200:
                    final_post[user_id] = target
                time.sleep(0.05)

    def grant_by_hand() -> None:
        with requests.Session() as session:
            session.headers.update(headers)
            for user_id in users:
                record(session.post(API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user_id), timeout=60, json={
                    "role_id": hand, "scope": {"kind": "post", "id": posts[0]}}), f"grant {user_id}")
                time.sleep(0.02)

    def grant_at_home() -> None:
        """The base role itself at the home of every third user while the tool runs: 201, or 409 assignment_exists
        when the tool was first; the tool then finds it "held at home now" (skipped) or gives it first (this 409)"""
        with requests.Session() as session:
            session.headers.update(headers)
            for index, user_id in enumerate(users):
                if index % 3 or user_id in movers:      # a moved user would get it at the old home
                    continue
                response = session.post(API + V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=user_id), timeout=60, json={
                    "role_id": operator_role, "scope": {"kind": "post", "id": posts[index]}})
                statuses.append(response.status_code)
                if response.status_code == 201:
                    home_granted.add(user_id)
                if response.status_code >= 500 or (response.status_code == 409 and response.json().get("code") != "assignment_exists"):
                    problems.append((f"grant at home {user_id}", response.status_code, response.text[:300]))
                time.sleep(0.02)

    threads = [threading.Thread(target=move_homes), threading.Thread(target=grant_by_hand), threading.Thread(target=grant_at_home)]
    for thread in threads:
        thread.start()
    first = tool("--apply")
    for thread in threads:
        thread.join()
    for number, run in enumerate((first, tool("--apply")), start=1):
        if run.returncode != 0 or "Traceback" in run.stderr or "1020" in run.stderr:
            problems.append((f"apply {number}", run.returncode, run.stderr[-800:]))
        print(f"apply {number}:", run.stdout.splitlines()[-1] if run.stdout else run.stderr[-300:])
    last = tool("--apply")
    if last.returncode != 0 or "fixed: 0, skipped: 0" not in last.stdout:
        problems.append(("third apply is not a no-op", last.returncode, last.stdout[-500:], last.stderr[-300:]))
    print("apply 3:", last.stdout.splitlines()[-1] if last.stdout else last.stderr[-300:])

    for user_id in users:
        body = ok(requests.get(API + V1.path(UserRoutes.USER_BY_ID, user_id=user_id), headers=headers, timeout=15))
        home = body["post_id"]
        if home != final_post[user_id]:
            problems.append(("home", user_id, home, final_post[user_id]))
        at_home = [row for row in assignments(user_id)
                   if row["role"]["id"] == operator_role and row["scope"] == {"kind": "post", "id": home, "name": row["scope"]["name"]}]
        if len(at_home) != 1:
            problems.append(("base role at home", user_id, kinds[user_id], len(at_home)))
        elsewhere = sorted((row["scope"]["kind"], row["scope"]["id"]) for row in assignments(user_id)
                           if row["role"]["id"] == operator_role and (row["scope"]["kind"], row["scope"]["id"]) != ("post", home))
        # Where the user's own grant came first the user was no longer listed: the extra nodes stay as given
        extras = {"one": corps[:1], "two": corps, "nowhere": []}[kinds[user_id]]
        expected = sorted(("group", corps_id) for corps_id in (extras if kinds[user_id] == "two" or user_id in home_granted else []))
        if elsewhere != expected:
            problems.append(("base role elsewhere", user_id, kinds[user_id], elsewhere))

    print("answers of the concurrent requests:", {code: statuses.count(code) for code in sorted(set(statuses))})
    print("PROBLEMS:", len(problems))
    for problem in problems:
        print("  ", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
