"""X-Workspace and X-Workspace-Mode: validation, the one 403, view mode and the read markers, the OpenAPI document"""
import pytest
from fastapi.routing import APIRoute
from sqlmodel import func, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.enums.general import UserType
from app.backend.enums.routes import (
    AuthRoutes,
    EventRoutes,
    MediaRoutes,
    MoveRoutes,
    ObservationRoutes,
    PostRoutes,
    UserRoutes,
)
from app.backend.errors.openapi import operation_problems
from app.backend.models.audit import AuditLog
from app.backend.models.observation import Observation
from app.backend.models.pending_move import PendingMove
from app.main import fastapi_app
from tests.helpers import give, make_admin, make_dictionary, make_group, make_post, make_user, observation_payload

ME = V1.path(AuthRoutes.ME)
WORK = "X-Workspace"
MODE = "X-Workspace-Mode"
CREATE = V1.path(ObservationRoutes.CREATE)


def _in(headers: dict, **extra) -> dict:
    return {**headers, **extra}


# ---------------------------------------------------------------- absent headers change nothing

async def test_a_valid_workspace_changes_no_answer(client, db, headers):
    admin = await make_admin(db)
    group = await make_group(db)
    await make_post(db, group_id=group.id)
    h = headers(admin)
    for path in (V1.path(UserRoutes.ROOT), V1.path(PostRoutes.ROOT), V1.path(ObservationRoutes.LIST_ALL), ME):
        plain = await client.get(path, headers=h)
        assert plain.status_code == 200, (path, plain.text)
        for workspace in ("root", f"g:{group.id}"):
            scoped = await client.get(path, headers=_in(h, **{WORK: workspace}))
            assert scoped.status_code == 200 and scoped.json() == plain.json(), (path, workspace)
        viewing = await client.get(path, headers=_in(h, **{WORK: "root", MODE: "view"}))
        assert viewing.status_code == 200 and viewing.json() == plain.json(), path


# ---------------------------------------------------------------- malformed values

@pytest.mark.parametrize("value", ["p:0", "p:-1", "p:007", "g:0", "g:abc", "x:1", "p:", "P:1", "", " root", "root "])
async def test_a_malformed_workspace_is_422_in_the_header(client, db, headers, value):
    response = await client.get(ME, headers=_in(headers(await make_admin(db)), **{WORK: value}))
    assert response.status_code == 422, (value, response.text)
    (error,) = response.json()["errors"]
    assert error["code"] == "workspace_invalid" and error["location"] == "header" and error["parameter"] == WORK


async def test_a_bad_mode_is_422_and_view_needs_a_workspace(client, db, headers):
    h = headers(await make_admin(db))
    bad = await client.get(ME, headers=_in(h, **{WORK: "root", MODE: "edit"}))
    assert bad.status_code == 422
    (error,) = bad.json()["errors"]
    assert error["code"] == "workspace_mode_invalid" and error["location"] == "header" and error["parameter"] == MODE
    lone = await client.get(ME, headers=_in(h, **{MODE: "view"}))
    assert lone.status_code == 422
    (error,) = lone.json()["errors"]
    assert error["code"] == "workspace_required" and error["location"] == "header"
    assert (await client.get(ME, headers=_in(h, **{MODE: "work"}))).status_code == 200
    assert (await client.get(ME, headers=_in(h, **{WORK: "root", MODE: "work"}))).status_code == 200


async def test_the_headers_come_after_authentication(client):
    response = await client.get(ME, headers={WORK: "junk"})
    assert response.status_code == 401


# ---------------------------------------------------------------- the one 403

async def _foreign_nodes(db):
    mine = await make_group(db, "Mine")
    foreign = await make_group(db, "Foreign unit")
    foreign_post = await make_post(db, "Foreign post", group_id=foreign.id)
    archived_post = await make_post(db, "Archived post", group_id=mine.id)
    archived_group = await make_group(db, "Archived group", parent_id=mine.id)
    archived_post.is_deleted = True
    db.add(archived_post)
    row = await db.get(type(archived_group), archived_group.id)
    row.is_deleted = True
    db.add(row)
    await db.commit()
    return mine, {"foreign group": f"g:{foreign.id}", "foreign post": f"p:{foreign_post.id}",
                  "archived post": f"p:{archived_post.id}", "archived group": f"g:{archived_group.id}",
                  "unknown post": "p:999999", "unknown group": "g:999999",
                  "huge post": "p:99999999999999999999999999"}


async def test_unopenable_workspace_answers_one_body(client, db, headers):
    mine, nodes = await _foreign_nodes(db)
    scoped = await make_user(db, user_type=UserType.ADMINISTRATOR)
    from app.backend.enums.general import Permissions as P
    await give(db, scoped, [P.POST_VIEW, P.SCOPE_GROUP_VIEW, P.OBSERVATION_VIEW], Node.group(mine.id))
    root_admin = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, root_admin, [P.POST_VIEW, P.SCOPE_GROUP_VIEW, P.OBSERVATION_VIEW], ROOT)
    # a caller with a grant at the root opens the foreign units; archived (no archive permission) and unknown ones
    # stay refused, with the same body
    for caller, refused in ((scoped, list(nodes)),
                            (root_admin, ["archived post", "archived group", "unknown post", "unknown group",
                                          "huge post"])):
        h = headers(caller)
        bodies = {}
        for name in refused:
            response = await client.get(ME, headers=_in(h, **{WORK: nodes[name]}))
            assert response.status_code == 403, (name, response.text)
            bodies[name] = response.json()
        first = next(iter(bodies.values()))
        assert all(body == first for body in bodies.values()), bodies
        assert first["code"] == "workspace_access_denied" and first["instance"] == ME
        text = str(first)
        for needle in ("Foreign", "Archived", "999999", "Mine", f"g:{mine.id}"):
            assert needle not in text, needle
        for key in ("workspace_key", "node_id", "node_kind", "post_id", "group_id"):
            assert key not in first
    assert (await client.get(ME, headers=_in(headers(root_admin), **{WORK: nodes["foreign group"]}))).status_code == 200
    # an administrator holding the archive permissions opens the archived ones
    for name in ("archived post", "archived group"):
        assert (await client.get(ME, headers=_in(headers(await make_admin(db)), **{WORK: nodes[name]}))).status_code == 200


async def test_a_grant_on_an_archived_node_opens_nothing(client, db, headers):
    from app.backend.enums.general import Permissions as P
    mine, nodes = await _foreign_nodes(db)
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    post_id = int(nodes["archived post"].split(":")[1])
    await give(db, user, [P.POST_VIEW, P.POST_ARCHIVE], Node.post(post_id))
    response = await client.get(ME, headers=_in(headers(user), **{WORK: nodes["archived post"]}))
    assert response.status_code == 403 and response.json()["code"] == "workspace_access_denied"


async def test_an_unopenable_workspace_wins_over_the_view_mode_refusal(client, db, headers):
    mine, nodes = await _foreign_nodes(db)
    h = headers(await make_admin(db))
    response = await client.post(CREATE, json={}, headers=_in(h, **{WORK: nodes["unknown post"], MODE: "view"}))
    assert response.status_code == 403 and response.json()["code"] == "workspace_access_denied"


# ---------------------------------------------------------------- view mode

async def _counts(db):
    observations = (await db.exec(select(func.count()).select_from(Observation))).one()
    audit = (await db.exec(select(func.count()).select_from(AuditLog))).one()
    return observations, audit


async def test_view_mode_refuses_a_write_and_leaves_no_trace(client, db, headers):
    admin = await make_admin(db)
    post = await make_post(db)
    dictionary = await make_dictionary(db)
    h = headers(admin)
    before = await _counts(db)
    body = observation_payload(post.id, dictionary["signal_type_id"])
    response = await client.post(CREATE, json=body, headers=_in(h, **{WORK: "root", MODE: "view"}))
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "workspace_read_only"
    assert await _counts(db) == before
    created = await client.post(CREATE, json=body, headers=_in(h, **{WORK: "root", MODE: "work"}))
    assert created.status_code == 200, created.text
    assert (await _counts(db))[0] == before[0] + 1


async def test_view_mode_lets_reads_through(client, db, headers):
    h = _in(headers(await make_admin(db)), **{WORK: "root", MODE: "view"})
    assert (await client.get(ME, headers=h)).status_code == 200
    assert (await client.get(V1.path(UserRoutes.ROOT), headers=h)).status_code == 200


async def test_view_mode_lets_the_marked_posts_through(client, db, headers):
    admin = await make_admin(db)
    h = _in(headers(admin), **{WORK: "root", MODE: "view"})
    checked = await client.post(V1.path(AuthRoutes.CHECK_PERMISSION), json={"all": ["post.view"]}, headers=h)
    assert checked.status_code == 200 and checked.json()["allowed"] is True
    report = await client.post(V1.path(ObservationRoutes.REPORT), json={}, headers=h)
    assert report.status_code != 403, report.text           # 422 for the empty body, past the gate
    attached = await client.post(V1.path(MediaRoutes.LIST_ALL_ATTACHED_MEDIA), json={"observation_id": 999999}, headers=h)
    assert attached.status_code == 404, attached.text
    out = await client.post(V1.path(AuthRoutes.LOGOUT), headers=h)
    assert out.status_code == 200, out.text


async def test_view_mode_allows_the_certificate_package_export(client, db, headers):
    """owner 2026-12-13 (Q14): export is a read in view mode; certificate.export and every other check still run"""
    admin = await make_admin(db)
    target = await make_user(db)
    path = V1.path(UserRoutes.USER_CERTIFICATE_EXPORT, user_id=target.id, certificate_id=999999)
    work = await client.post(path, headers=_in(headers(admin), **{WORK: "root"}))
    view = await client.post(path, headers=_in(headers(admin), **{WORK: "root", MODE: "view"}))
    assert view.status_code == work.status_code != 403, view.text
    assert view.json()["code"] == work.json()["code"] == "certificate_not_found"
    # the permission is still needed
    plain = await make_user(db)
    refused = await client.post(path, headers=_in(headers(plain), **{WORK: "root", MODE: "view"}))
    assert refused.status_code == 403 and refused.json()["code"] != "workspace_read_only"
    # an unmarked write is refused in view mode
    revoke = V1.path(UserRoutes.USER_CERTIFICATE_REVOKE, user_id=target.id, certificate_id=999999)
    assert (await client.post(revoke, headers=_in(headers(admin), **{WORK: "root", MODE: "view"}))
            ).json()["code"] == "workspace_read_only"


async def test_get_move_in_view_mode_runs_no_due_move(client, db, headers, monkeypatch):
    from app.backend.api.v1 import moves as moves_module
    admin = await make_admin(db)
    post = await make_post(db)
    move = PendingMove(node_kind="post", node_id=post.id, target_group_id=None, requested_by=admin.id)
    db.add(move)
    await db.commit()
    await db.refresh(move)
    calls = []

    async def due(session, move_id):
        calls.append(move_id)
        return False

    monkeypatch.setattr(moves_module, "run_due_move", due)
    path = V1.path(MoveRoutes.MOVE_BY_ID, move_id=move.id)
    h = headers(admin)
    assert (await client.get(path, headers=_in(h, **{WORK: "root", MODE: "view"}))).status_code == 200
    assert calls == []
    assert (await client.get(path, headers=_in(h, **{WORK: "root", MODE: "work"}))).status_code == 200
    assert calls == [move.id]
    # a refused POST in view mode writes nothing
    cancel = V1.path(MoveRoutes.MOVE_CANCEL, move_id=move.id)
    refused = await client.post(cancel, headers=_in(h, **{WORK: "root", MODE: "view"}))
    assert refused.status_code == 403 and refused.json()["code"] == "workspace_read_only"


# ---------------------------------------------------------------- the event stream and the document

async def test_the_event_stream_ignores_both_headers(client, db, headers):
    fastapi_app.state.event_hub = None
    user = await make_user(db)
    answer = await client.get(V1.path(EventRoutes.STREAM),
                              headers=_in(headers(user), **{WORK: "junk", MODE: "nonsense"}))
    assert answer.status_code == 204, answer.text


def _routes():
    for route in fastapi_app.routes:
        if isinstance(route, APIRoute) and V1.owns(route.path) and route.include_in_schema:
            yield route


def test_every_operation_behind_the_headers_declares_both_403_and_the_header_parameters():
    document = V1.openapi(fastapi_app)
    stream = V1.path(EventRoutes.STREAM)
    for route in _routes():
        for method in route.methods:
            operation = document["paths"][route.path_format][method.lower()]
            names = {parameter["name"] for parameter in operation.get("parameters", [])}
            has_headers = {WORK, MODE} <= names
            from app.backend.auth.route_access import _find_require
            guarded = _find_require(route.dependant) is not None
            if route.path_format == stream:
                assert not has_headers
                continue
            assert has_headers == guarded, (method, route.path_format)
            if guarded:
                codes = set(operation_problems(operation).get("403", []))
                assert "workspace_access_denied" in codes, (method, route.path_format)
                # read-only is declared exactly where it can be answered: a write that is not marked a read
                answers_read_only = method.upper() not in ("GET", "HEAD", "OPTIONS") and not operation.get("x-workspace-read")
                assert ("workspace_read_only" in codes) == answers_read_only, (method, route.path_format)
    login = document["paths"][V1.path(AuthRoutes.LOGIN)]["post"]
    assert not {WORK, MODE} & {parameter["name"] for parameter in login.get("parameters", [])}


def test_the_read_markers_are_in_the_document():
    document = V1.openapi(fastapi_app)
    marked = {(method.upper(), path) for path, item in document["paths"].items()
              for method, operation in item.items() if operation.get("x-workspace-read")}
    assert marked == {
        ("POST", V1.path(AuthRoutes.CHECK_PERMISSION)), ("POST", V1.path(AuthRoutes.LOGOUT)),
        ("POST", V1.path(ObservationRoutes.REPORT)), ("POST", V1.path(MediaRoutes.LIST_ALL_ATTACHED_MEDIA)),
        ("POST", V1.path(UserRoutes.USER_CERTIFICATE_EXPORT)),
    }


async def test_view_mode_refuses_the_share_link(client, db, headers):
    """a share link is an unauthenticated bearer URL: not a read (owner decision only for the .p12 export)"""
    admin = await make_admin(db)
    path = V1.path(MediaRoutes.MEDIA_SHARE, media_id=999999)
    view = await client.post(path, json={}, headers=_in(headers(admin), **{WORK: "root", MODE: "view"}))
    assert view.status_code == 403 and view.json()["code"] == "workspace_read_only", view.text
    work = await client.post(path, json={}, headers=_in(headers(admin), **{WORK: "root", MODE: "work"}))
    assert work.status_code == 404, work.text
