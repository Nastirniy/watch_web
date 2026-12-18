"""Every observation report export writes one audit row (category exports): what was asked, what came out, the hash
of the file, the unit it covers, and the file carries the request id the row has."""
import io
from hashlib import sha256

import openpyxl
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.api.v1 import observations as observations_routes
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.config import settings
from app.backend.enums.audit import SWITCHABLE, AuditCategory, AuditEvent
from app.backend.enums.general import BuiltinRole, Permissions, UserType
from app.backend.enums.routes import AuditRoutes, ObservationRoutes
from app.backend.models.audit import AuditLog
from tests.helpers import (
    assign,
    builtin_role,
    make_admin,
    make_dictionary,
    make_group,
    make_observation,
    make_post,
    make_role,
    make_user,
)

REPORT = V1.path(ObservationRoutes.REPORT)
ENTRIES = V1.path(AuditRoutes.ROOT)


async def _rows(db) -> list:
    result = await db.exec(select(AuditLog).where(col(AuditLog.event) == AuditEvent.OBSERVATION_REPORT_EXPORT.code)
                           .order_by(AuditLog.id).execution_options(populate_existing=True))
    return result.all()


async def _units(db):
    """corps > brigade A > posts a1, a2; corps > brigade B > post b"""
    corps = await make_group(db, kind="corps")
    brigade_a = await make_group(db, parent_id=corps.id, kind="brigade")
    brigade_b = await make_group(db, parent_id=corps.id, kind="brigade")
    return (corps, brigade_a, brigade_b,
            await make_post(db, group_id=brigade_a.id), await make_post(db, group_id=brigade_a.id),
            await make_post(db, group_id=brigade_b.id))


async def _administrator_at(db, node: Node):
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, user, await builtin_role(db, BuiltinRole.ADMINISTRATOR), node)
    return user


async def test_export_writes_one_audit_row(client, db, headers):
    admin = await make_admin(db)
    post = await make_post(db)
    ids = await make_dictionary(db)
    first = await make_observation(db, admin, post, ids["signal_type_id"], bands=[("rc", "1", "2"), ("video", "3", "4")])
    second = await make_observation(db, admin, post, ids["signal_type_id"])
    response = await client.post(REPORT, json={"report_type": "all_fields", "observation_ids": [first.id, second.id]},
                                 headers=headers(admin))
    assert response.status_code == 200, response.text
    [row] = await _rows(db)
    assert row.params == {"report_type": "all_fields", "row_count": 3, "observation_count": 2,
                          "result_post_count": 1, "coverage": "all",
                          "file_sha256": sha256(response.content).hexdigest()}
    assert row.category == "exports"
    assert row.request_id == response.headers["X-Request-ID"]
    assert row.user_id == admin.id
    assert row.new_values["filters"] == {"report_type": "all_fields", "observation_ids_count": 2}
    assert row.new_values["post_ids"] == [post.id]


async def test_export_scope_is_the_common_unit(client, db, headers):
    corps, brigade_a, _, post_a1, post_a2, post_b = await _units(db)
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    for post in (post_a1, post_a2, post_b):
        await make_observation(db, admin, post, ids["signal_type_id"])
    body = {"report_type": "all_fields"}
    await client.post(REPORT, json={**body, "post_ids": [post_a1.id, post_a2.id]}, headers=headers(admin))
    await client.post(REPORT, json={**body, "post_ids": [post_a1.id, post_b.id]}, headers=headers(admin))
    first, second = await _rows(db)
    assert (first.scope_key, second.scope_key) == (Node.group(brigade_a.id).key, Node.group(corps.id).key)

    reader = await _administrator_at(db, Node.group(brigade_a.id))
    response = await client.get(ENTRIES, params={"page_size": 200}, headers=headers(reader))
    listed = {entry["id"] for entry in response.json()}
    assert first.id in listed and second.id not in listed


async def test_limited_caller_coverage(client, db, headers):
    _, brigade_a, _, post_a1, _, _ = await _units(db)
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    await make_observation(db, admin, post_a1, ids["signal_type_id"])
    limited = await _administrator_at(db, Node.group(brigade_a.id))
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=headers(limited))
    assert response.status_code == 200, response.text
    [row] = await _rows(db)
    assert row.params["coverage"] == "limited"
    assert row.scope_key == Node.post(post_a1.id).key


async def test_export_scope_covers_the_requested_posts(client, db, headers):
    """A2: the filters of the row name every requested post, so the row is scoped to a node holding them all, not
    only the posts the result came from (an audit reader at a1 must not see the id of b)"""
    corps, _, _, post_a1, _, post_b = await _units(db)
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    await make_observation(db, admin, post_a1, ids["signal_type_id"])
    response = await client.post(REPORT, json={"report_type": "all_fields", "post_ids": [post_a1.id, post_b.id]},
                                 headers=headers(admin))
    assert response.status_code == 200, response.text
    [row] = await _rows(db)
    assert row.new_values["post_ids"] == [post_a1.id]
    assert row.scope_key == Node.group(corps.id).key


async def test_export_scope_covers_the_requested_units(client, db, headers):
    """W2: the filters name corps_ids / brigade_ids too, so the row is scoped to a node holding every requested unit
    that exists; an unknown unit id has no node and moves nothing (nor do user ids)"""
    corps, brigade_a, brigade_b, post_a1, _, _ = await _units(db)
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    await make_observation(db, admin, post_a1, ids["signal_type_id"])
    body = {"report_type": "all_fields", "user_ids": [admin.id], "placement": "current"}
    for units in ([brigade_a.id, brigade_b.id], [brigade_a.id, 999999]):
        response = await client.post(REPORT, json={**body, "brigade_ids": units}, headers=headers(admin))
        assert response.status_code == 200, response.text
    both, unknown = await _rows(db)
    assert both.new_values["post_ids"] == unknown.new_values["post_ids"] == [post_a1.id]
    assert both.scope_key == Node.group(corps.id).key, "brigade B is named in the filters"
    assert unknown.scope_key == Node.group(brigade_a.id).key


async def test_zero_row_export_of_a_limited_caller_is_scoped_to_its_coverage(client, db, headers):
    _, brigade_a, _, _, _, _ = await _units(db)
    limited = await _administrator_at(db, Node.group(brigade_a.id))
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=headers(limited))
    assert response.status_code == 200, response.text
    [row] = await _rows(db)
    assert row.params["row_count"] == 0 and row.params["coverage"] == "limited"
    assert row.scope_key == Node.group(brigade_a.id).key, "the lowest node holding every post of the scope"


async def test_zero_row_export_of_a_root_caller_is_scoped_to_the_root(client, db, headers):
    await _units(db)
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=headers(await make_admin(db)))
    assert response.status_code == 200, response.text
    [row] = await _rows(db)
    assert row.params["row_count"] == 0 and row.params["coverage"] == "all"
    assert row.scope_key == ROOT.key


async def test_export_with_an_empty_scope(client, db, headers):
    """observation.view at one brigade, export.create at another: no post has both; 0 rows, the row at the root"""
    _, brigade_a, brigade_b, post_a1, _, _ = await _units(db)
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    await make_observation(db, admin, post_a1, ids["signal_type_id"])
    user = await make_user(db)
    await assign(db, user, await make_role(db, [Permissions.OBSERVATION_VIEW]), Node.group(brigade_a.id))
    await assign(db, user, await make_role(db, [Permissions.EXPORT_CREATE]), Node.group(brigade_b.id))
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=headers(user))
    assert response.status_code == 200, response.text
    texts = {cell.value for row in openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows()
             for cell in row}
    assert "пости в межах ваших прав: 0" in texts, "no unit list without a post"
    [row] = await _rows(db)
    assert row.params["row_count"] == 0 and row.params["coverage"] == "limited"
    assert row.scope_key == ROOT.key


async def test_failed_audit_row_sends_no_file(client, db, headers, monkeypatch):
    async def fails(*args, **kwargs):
        raise RuntimeError("audit insert failed")
    monkeypatch.setattr(observations_routes, "create_audit_log", fails)
    admin = await make_admin(db)
    post = await make_post(db)
    ids = await make_dictionary(db)
    await make_observation(db, admin, post, ids["signal_type_id"])
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=headers(admin))
    assert response.status_code == 500, response.status_code
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "internal_error"
    assert await _rows(db) == []


async def test_no_audit_row_when_refused(client, db, headers, monkeypatch):
    _, brigade_a, _, post_a1, _, post_b = await _units(db)
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    await make_observation(db, admin, post_a1, ids["signal_type_id"])
    limited = await _administrator_at(db, Node.group(brigade_a.id))
    denied = await client.post(REPORT, json={"report_type": "all_fields", "post_ids": [post_b.id]},
                               headers=headers(limited))
    assert denied.status_code == 403
    monkeypatch.setattr(settings.reports, "max_rows", 0)
    too_large = await client.post(REPORT, json={"report_type": "all_fields"}, headers=headers(admin))
    assert too_large.status_code == 422 and too_large.json()["code"] == "report_too_large"
    assert await _rows(db) == []


async def test_file_carries_export_id(client, db, headers):
    admin = await make_admin(db)
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=headers(admin))
    assert response.status_code == 200, response.text
    request_id = response.headers["X-Request-ID"]
    book = openpyxl.load_workbook(io.BytesIO(response.content))
    texts = {cell.value for row in book.active.iter_rows() for cell in row}
    assert f"Ідентифікатор вивантаження: {request_id}" in texts
    assert {prop.name: prop.value for prop in book.custom_doc_props.props} == {"export_id": request_id}


def test_exports_is_switchable():
    assert AuditCategory.EXPORTS in SWITCHABLE
