"""The version of the scope tree and its purge on MariaDB (innodb_snapshot_isolation): what the SQLite tests cannot race.

Not part of the pytest suite. It needs a throwaway MariaDB 11.8, the schema migrated, and the API of the checked-out
commit started against it in the development environment; the script itself reads the same MYSETTINGS_* variables
(it calls the purge, services/scope/tree_changes.py remove_old, in its own process against the same database):

    docker run -d --name ww-tree-check -p 127.0.0.1:33151:3306 -e MARIADB_DATABASE=radio_monitoring \
        -e MARIADB_USER=radio_user -e MARIADB_PASSWORD=check_password -e MARIADB_ROOT_PASSWORD=check_root \
        mariadb:11.8 --default-time-zone=+00:00
    # MYSETTINGS_APP__ENVIRONMENT=development, MYSETTINGS_DATABASE__HOST=127.0.0.1, __PORT=33151, __NAME, __USER,
    # __PASSWORD as above, MYSETTINGS_STORAGE__UPLOAD_PATH / __TEMP_PATH in a scratch folder, then:
    venv/Scripts/python -m app.backend.cli.migrations_manager migrate
    venv/Scripts/python -m uvicorn app.main:fastapi_app --host 127.0.0.1 --port 33152
    venv/Scripts/python tests/docker/scope_tree_changes.py     # TREE_CHECK_API=http://127.0.0.1:33152 by default
    docker rm -f -v ww-tree-check

The version a reader computes is COUNT(*) + SUM(removed) and MAX(id) of scope_tree_changes in its own snapshot
(auth/tree_cache.py). Checks (a number per check is printed; exit 0 only when every one holds):
  S1  sequential API writes (post create / move / archive / restore, group create / move / archive / restore):
      each one adds exactly one row, the version moves forward and the tree content changes with it
  S2  a purge of everything but the newest row after S1: the count + sum grows by exactly one per batch, the
      tree content is the same, one row is left, the version equals no version seen before
  S3  writers (posts, groups), readers that keep the api cache primed, snapshot observers and two sweeps running
      at once for 20 seconds: no 5xx, no error from the purge; after every committed write the version a new
      snapshot reads is greater than before it; per observer the version never goes back; one version never
      stands for two tree contents; a workspace on a new node opens, on an archived node is refused at once (the
      api process reloads its cached tree); the rows ever committed are exactly the writes plus the batches
  S4  three sweeps at once over rows made by the API: no error, the rows removed are counted once (the sum of what
      the calls return is the rows the table lost, the version grew by the batches that committed)
  S5  the api cache against a purge: prime, change, purge, ask (and prime, purge, change, ask): the answer follows
      the change at once
"""
from __future__ import annotations

import asyncio
import itertools
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pymysql
import requests
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.backend.api.v1 import V1  # paths from the route enums, CLAUDE.md
from app.backend.database import close_db, get_session_maker
from app.backend.enums.routes import AuthRoutes, PostRoutes, ScopeGroupRoutes
from app.backend.services.scope import tree_changes as scope_tree_changes

API = os.environ.get("TREE_CHECK_API", "http://127.0.0.1:33152")
DB = {
    "host": os.environ.get("MYSETTINGS_DATABASE__HOST", "127.0.0.1"),
    "port": int(os.environ.get("MYSETTINGS_DATABASE__PORT", "33151")),
    "user": os.environ.get("MYSETTINGS_DATABASE__USER", "radio_user"),
    "password": os.environ.get("MYSETTINGS_DATABASE__PASSWORD", "check_password"),
    "database": os.environ.get("MYSETTINGS_DATABASE__NAME", "radio_monitoring"),
}
LOGIN = {
    "certificate_cn": "admin@radiomonitoring.local",
    "certificate_serial": "ABC123DEF456",
    "certificate_fingerprint": "12:34:56:78:90:AB:CD:EF:12:34:56:78:90:AB:CD:EF:12:34:56:78",
}
RUN = str(int(time.time()))[-6:]
BATCH = 4
SOAK_SECONDS = 20
Version = Tuple[int, int]       # (rows ever committed, MAX(id))
Signature = Tuple[Any, ...]

headers: Dict[str, str] = {}
failures: List[str] = []
checks: Dict[str, int] = {}
seen: Dict[Version, Signature] = {}     # every version observed, with the tree content it stood for
seen_lock = threading.Lock()
codes = itertools.count(1)


def fail(scenario: str, text: str) -> None:
    failures.append(f"{scenario}: {text}")


def check(scenario: str, condition: bool, text: str) -> None:
    checks[scenario] = checks.get(scenario, 0) + 1
    if not condition:
        fail(scenario, text)


local = threading.local()      # one http session and one database connection per thread: no port per request


def connect() -> pymysql.connections.Connection:
    connection = getattr(local, "connection", None)
    if connection is None:
        connection = local.connection = pymysql.connect(**DB, autocommit=True)
    connection.ping(reconnect=True)
    return connection


def table_version(cursor: Any) -> Version:
    cursor.execute("SELECT COUNT(*) + COALESCE(SUM(removed), 0), COALESCE(MAX(id), 0) FROM scope_tree_changes")
    rows, last = cursor.fetchone()
    return int(rows), int(last)


def read_version() -> Version:
    """The version in a snapshot of its own (one autocommit statement)"""
    with connect().cursor() as cursor:
        return table_version(cursor)


def read_snapshot() -> Tuple[Version, Signature, int]:
    """The version and the tree content of one snapshot (the version is the first read, so the snapshot starts
    there), and the number of rows of the table"""
    connection = connect()
    with connection.cursor() as cursor:
        cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
        version = table_version(cursor)
        cursor.execute("SELECT id, group_id, is_deleted FROM posts ORDER BY id")
        posts = tuple(tuple(row) for row in cursor.fetchall())
        cursor.execute("SELECT id, parent_id, is_deleted, kind FROM scope_groups ORDER BY id")
        groups = tuple(tuple(row) for row in cursor.fetchall())
        cursor.execute("SELECT COUNT(*) FROM scope_tree_changes")
        (rows,) = cursor.fetchone()
        cursor.execute("COMMIT")
    return version, (posts, groups), int(rows)


def record(version: Version, signature: Signature, scenario: str) -> None:
    """One version may stand for one tree content only (and the content tells what the version must be, so a purge
    never makes a version meet a content it did not have)"""
    with seen_lock:
        known = seen.setdefault(version, signature)
    check(scenario, known == signature, f"version {version} seen with two tree contents")


def ok(response: requests.Response, *accepted: int) -> Dict[str, Any]:
    assert response.status_code in (accepted or (200, 201)), (
        response.request.method, response.url, response.status_code, response.text[:300])
    return response.json() if response.content else {}


def call(method: str, path: str, extra_headers: Optional[Dict[str, str]] = None, **kwargs: Any) -> requests.Response:
    session = getattr(local, "session", None)
    if session is None:
        session = local.session = requests.Session()
    return session.request(method, API + path, headers={**headers, **(extra_headers or {})}, timeout=60, **kwargs)


def workspace_status(key: str) -> int:
    return call("GET", V1.path(AuthRoutes.ME), {"X-Workspace": key}).status_code


def listed(parent_key: str, key: str) -> bool:
    """Whether the workspace list of a node (archived nodes left out) names the child: what the caller's tree says"""
    body = ok(call("GET", V1.path(AuthRoutes.WORKSPACES), params={"parent": parent_key, "page_size": 100}), 200)
    return key in [item["key"] for item in body["items"]]


def new_post(group_id: Optional[int] = None) -> int:
    n = next(codes)
    body: Dict[str, Any] = {"name": f"Post {RUN} {n}", "code": f"T{RUN}{n}", "place_text": f"Place {RUN}"}
    if group_id is not None:
        body["group_id"] = group_id
    return int(ok(call("POST", V1.path(PostRoutes.ROOT), json=body))["id"])


def new_group(parent_id: Optional[int] = None) -> int:
    body: Dict[str, Any] = {"name": f"Group {RUN} {next(codes)}", "parent_id": parent_id}
    return int(ok(call("POST", V1.path(ScopeGroupRoutes.ROOT), json=body))["id"])


def move_post(post_id: int, group_id: Optional[int], expected: Optional[int]) -> None:
    ok(call("PUT", V1.path(PostRoutes.POST_BY_ID, post_id=post_id),
            json={"group_id": group_id, "expected_group_id": expected}), 200)


def move_group(group_id: int, parent_id: Optional[int], expected: Optional[int]) -> None:
    ok(call("PATCH", V1.path(ScopeGroupRoutes.GROUP_BY_ID, group_id=group_id),
            json={"parent_id": parent_id, "expected_parent_id": expected}), 200)


def post_action(action: PostRoutes, post_id: int) -> None:
    ok(call("POST", V1.path(action, post_id=post_id)), 200)


def group_action(action: ScopeGroupRoutes, group_id: int) -> None:
    ok(call("POST", V1.path(action, group_id=group_id)), 200)


async def sweep(maker: Any, batch: int = BATCH) -> int:
    """The purge of everything but the newest row (keep 0 seconds): the rows removed"""
    return await scope_tree_changes.remove_old(maker, keep_seconds=0, batch=batch)


def batches_of(removed: int, batch: int = BATCH) -> int:
    return math.ceil(removed / batch)


def s1_sequential() -> None:
    name = "S1 sequential writes"
    post = new_post()
    group = new_group()
    other = new_group()
    steps: List[Tuple[str, Callable[[], None]]] = [
        ("post move into group", lambda: move_post(post, group, None)),
        ("post archive", lambda: post_action(PostRoutes.POST_ARCHIVE, post)),
        ("post restore", lambda: post_action(PostRoutes.POST_RESTORE, post)),
        ("group move under group", lambda: move_group(other, group, None)),
        ("group move to root", lambda: move_group(other, None, group)),
        ("group archive", lambda: group_action(ScopeGroupRoutes.GROUP_ARCHIVE, other)),
        ("group restore", lambda: group_action(ScopeGroupRoutes.GROUP_RESTORE, other)),
        ("post create in group", lambda: new_post(group)),
        ("group create under group", lambda: new_group(group)),
    ]
    before, signature, _ = read_snapshot()
    record(before, signature, name)
    for label, step in steps:
        step()
        after, new_signature, _ = read_snapshot()
        record(after, new_signature, name)
        check(name, after[0] == before[0] + 1, f"{label}: rows {before[0]} -> {after[0]}, one expected")
        check(name, after[1] > before[1], f"{label}: MAX(id) {before[1]} -> {after[1]}")
        check(name, new_signature != signature, f"{label}: the tree content did not change")
        before, signature = after, new_signature
    print(f"S1: {len(steps)} writes, each +1 row, content changed each time; version now {before}")


def s2_purge(loop: asyncio.AbstractEventLoop, maker: Any) -> None:
    name = "S2 purge"
    before, signature, rows_before = read_snapshot()
    with seen_lock:
        earlier = set(seen)
    removed = loop.run_until_complete(sweep(maker))
    after, new_signature, rows_after = read_snapshot()
    record(after, new_signature, name)
    batches = batches_of(removed)
    check(name, removed > 0, "nothing was purged: the check needs rows")
    check(name, after[0] == before[0] + batches, f"rows ever committed {before[0]} -> {after[0]}, +{batches} expected")
    check(name, after[1] > before[1], f"MAX(id) {before[1]} -> {after[1]}")
    check(name, new_signature == signature, "the tree content changed in a purge")
    # the newest row before the purge stays, and the last batch adds its own row
    check(name, rows_after == 2, f"{rows_after} rows left, the old newest and the purge's own expected")
    check(name, rows_before - removed + batches == rows_after, "the rows of the table do not add up")
    check(name, after not in earlier, f"the version {after} was seen before the purge")
    check(name, all(after[0] > version[0] for version in earlier), f"the version {after} is not above all earlier ones")
    again = loop.run_until_complete(sweep(maker))
    final = read_version()
    # keep 0 seconds: the row that stayed is old now, so it goes and the purge's row replaces it
    check(name, final[0] == after[0] + batches_of(again), f"a second purge: {after} -> {final} for {again} rows")
    print(f"S2: removed {removed} rows in {batches} batches, version {before} -> {after}, {rows_after} rows left")


class Totals:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.writes = 0
        self.server_errors = 0
        self.swept: List[int] = []


def s3_soak(loop: asyncio.AbstractEventLoop, maker: Any) -> None:
    name = "S3 concurrent"
    totals = Totals()
    stop = threading.Event()
    start_version, start_signature, start_rows = read_snapshot()
    record(start_version, start_signature, name)

    def written(label: str, write: Callable[[], None], watch: Optional[Callable[[], None]] = None) -> None:
        """One write: the version a snapshot taken after it reads is greater than the one before it"""
        before = read_version()
        try:
            write()
        except AssertionError as exc:
            with totals.lock:
                totals.server_errors += 1
            fail(name, f"{label}: {exc}")
            return
        after = read_version()
        with totals.lock:
            totals.writes += 1
        check(name, after[0] > before[0], f"{label}: the version did not move {before} -> {after}")
        if watch is not None:
            watch()

    def expect_listed(parent_key: str, key: str, shown: bool, label: str) -> Callable[[], None]:
        def run() -> None:
            got = listed(parent_key, key)
            check(name, got == shown, f"{label}: {key} under {parent_key} listed {got}, {shown} expected")
        return run

    def post_cycle() -> None:
        post: List[int] = []
        group: List[int] = []
        try:
            written("group create", lambda: group.append(new_group()))
            written("post create", lambda: post.append(new_post()),
                    lambda: check(name, workspace_status(f"p:{post[0]}") == 200, "a new post is not open"))
            if not post or not group:
                return
            where, key = f"g:{group[0]}", f"p:{post[0]}"
            written("post move", lambda: move_post(post[0], group[0], None),
                    expect_listed(where, key, True, "moved post"))
            written("post archive", lambda: post_action(PostRoutes.POST_ARCHIVE, post[0]),
                    expect_listed(where, key, False, "archived post"))
            written("post restore", lambda: post_action(PostRoutes.POST_RESTORE, post[0]),
                    expect_listed(where, key, True, "restored post"))
            written("post archive", lambda: post_action(PostRoutes.POST_ARCHIVE, post[0]))
            written("group archive", lambda: group_action(ScopeGroupRoutes.GROUP_ARCHIVE, group[0]))
        except AssertionError as exc:
            fail(name, f"post writer: {exc}")

    def group_cycle() -> None:
        groups: List[int] = []
        try:
            written("group create", lambda: groups.append(new_group()),
                    lambda: check(name, workspace_status(f"g:{groups[0]}") == 200, "a new group is not open"))
            if not groups:
                return
            written("sub group create", lambda: groups.append(new_group(groups[0])),
                    lambda: check(name, listed(f"g:{groups[0]}", f"g:{groups[1]}"), "a new sub group is not listed"))
            if len(groups) < 2:
                return
            written("sub group archive", lambda: group_action(ScopeGroupRoutes.GROUP_ARCHIVE, groups[1]),
                    expect_listed(f"g:{groups[0]}", f"g:{groups[1]}", False, "archived group"))
            written("group archive", lambda: group_action(ScopeGroupRoutes.GROUP_ARCHIVE, groups[0]))
            written("group restore", lambda: group_action(ScopeGroupRoutes.GROUP_RESTORE, groups[0]))
        except AssertionError as exc:
            fail(name, f"group writer: {exc}")

    def post_writer() -> None:
        while not stop.is_set():
            post_cycle()

    def group_writer() -> None:
        while not stop.is_set():
            group_cycle()

    def reader() -> None:
        # keeps the cache of the api process primed with the tree of the moment
        while not stop.is_set():
            status = call("GET", V1.path(AuthRoutes.ME)).status_code
            check(name, status == 200, f"a reader got {status}")

    def observer() -> None:
        last: Version = (0, 0)
        while not stop.is_set():
            version, signature, _ = read_snapshot()
            record(version, signature, name)
            check(name, version[0] >= last[0] and version[1] >= last[1], f"the version went back {last} -> {version}")
            last = version

    threads = [threading.Thread(target=run) for run in (post_writer, post_writer, group_writer, reader, reader,
                                                        observer, observer)]
    for thread in threads:
        thread.start()

    async def sweeper() -> None:
        while not stop.is_set():
            try:
                removed = await sweep(maker, batch=3)
            except SQLAlchemyError as exc:     # a database error of the purge is a finding
                fail(name, f"the purge raised {type(exc).__name__}: {str(exc)[:200]}")
                continue
            with totals.lock:
                totals.swept.append(removed)
            await asyncio.sleep(0.05)

    async def soak() -> None:
        task = asyncio.gather(sweeper(), sweeper())
        await asyncio.sleep(SOAK_SECONDS)
        stop.set()
        await task

    loop.run_until_complete(soak())
    for thread in threads:
        thread.join()
    end_version, end_signature, end_rows = read_snapshot()
    record(end_version, end_signature, name)
    batches = sum(batches_of(removed, 3) for removed in totals.swept)
    check(name, totals.server_errors == 0, f"{totals.server_errors} writes answered something but 2xx")
    check(name, totals.writes > 0 and batches > 0, f"writes {totals.writes}, batches {batches}: no overlap tested")
    committed = end_version[0] - start_version[0]
    gap = end_version[1] - start_version[1]
    check(name, committed == totals.writes + batches,
          f"rows ever committed grew by {committed}, writes {totals.writes} + batches {batches} expected")
    check(name, gap == committed, f"MAX(id) grew by {gap}, rows ever committed by {committed} (a gap or a rollback)")
    check(name, start_rows + totals.writes + batches - sum(totals.swept) == end_rows,
          f"table rows {start_rows} -> {end_rows} do not match the writes, batches and rows removed")
    print(f"S3: {totals.writes} writes, {sum(totals.swept)} rows removed in {batches} batches by "
          f"{len(totals.swept)} sweep calls, version {start_version} -> {end_version}, {len(seen)} versions seen")


def s4_sweeps(loop: asyncio.AbstractEventLoop, maker: Any) -> None:
    name = "S4 concurrent sweeps"
    loop.run_until_complete(sweep(maker))
    for _ in range(18):
        group = new_group()
        group_action(ScopeGroupRoutes.GROUP_ARCHIVE, group)
    before, signature, rows_before = read_snapshot()
    check(name, rows_before > 30, f"{rows_before} rows only")
    results: List[List[int]] = []
    errors: List[str] = []

    async def worker() -> None:
        removed: List[int] = []
        for _ in range(8):
            try:
                one = await sweep(maker, batch=3)
            except SQLAlchemyError as exc:     # a database error of the purge is a finding
                errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
                break
            removed.append(one)
        results.append(removed)

    async def together() -> None:
        await asyncio.gather(worker(), worker(), worker())

    loop.run_until_complete(together())
    after, new_signature, rows_after = read_snapshot()
    record(after, new_signature, name)
    removed_all = sum(sum(removed) for removed in results)
    batches = sum(batches_of(one, 3) for removed in results for one in removed)
    check(name, not errors, f"errors: {errors}")
    check(name, new_signature == signature, "the tree content changed in a purge")
    check(name, after[0] == before[0] + batches, f"rows ever committed {before[0]} -> {after[0]}, +{batches} expected")
    check(name, rows_before - removed_all + batches == rows_after, "the rows removed are not the rows the table lost")
    print(f"S4: {rows_before} rows, 3 sweeps removed {removed_all} in {batches} batches "
          f"({[len(removed) for removed in results]} calls), version {before} -> {after}")


def s5_cache(loop: asyncio.AbstractEventLoop, maker: Any) -> None:
    name = "S5 api cache and purge"
    call("GET", V1.path(AuthRoutes.ME))
    parent = new_group()
    group = new_group(parent)
    for _ in range(3):
        call("GET", V1.path(AuthRoutes.ME))
    check(name, workspace_status(f"g:{group}") == 200, "a new group is not open (create)")
    loop.run_until_complete(sweep(maker))
    check(name, workspace_status(f"g:{group}") == 200, "the group is gone after a purge")
    # prime, archive, purge at once: the cached tree is older than both
    call("GET", V1.path(AuthRoutes.ME))
    group_action(ScopeGroupRoutes.GROUP_ARCHIVE, group)
    loop.run_until_complete(sweep(maker))
    check(name, not listed(f"g:{parent}", f"g:{group}"), "archived group still listed after archive + purge")
    # prime, purge, then change: the entry holds the version of the purge
    call("GET", V1.path(AuthRoutes.ME))
    loop.run_until_complete(sweep(maker))
    call("GET", V1.path(AuthRoutes.ME))
    post = new_post(parent)
    check(name, listed(f"g:{parent}", f"p:{post}"), "a new post is not listed after prime, purge, create")
    post_action(PostRoutes.POST_ARCHIVE, post)
    check(name, not listed(f"g:{parent}", f"p:{post}"), "an archived post is still listed")
    # purge between a change and the first request that sees it
    other = new_post(parent)
    loop.run_until_complete(sweep(maker))
    check(name, listed(f"g:{parent}", f"p:{other}"), "a new post is not listed after create + purge")
    print(f"S5: {checks[name]} checks")


def main() -> int:
    token = requests.post(API + V1.path(AuthRoutes.LOGIN), json=LOGIN, timeout=30)
    assert token.status_code == 200, token.text
    headers["Authorization"] = f"Bearer {token.json()['access_token']}"
    loop = asyncio.new_event_loop()
    maker = loop.run_until_complete(get_session_maker())
    try:
        s1_sequential()
        s2_purge(loop, maker)
        s3_soak(loop, maker)
        s4_sweeps(loop, maker)
        s5_cache(loop, maker)
    finally:
        loop.run_until_complete(close_db())
        loop.close()
    for scenario in sorted(checks):
        print(f"{checks[scenario]:6d} checks  {scenario}")
    print("PROBLEMS:", len(failures))
    for text in sorted(set(failures))[:40]:
        print("  ", text)
    seen_versions: Set[Version] = set(seen)
    print(f"{len(seen_versions)} distinct versions observed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
