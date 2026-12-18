"""The export of the audit log (part 6, task 11): GET /audit-logs/export, the list's filters and narrowing, streamed
as JSON lines (the list's entry models) or CSV. The route is the readers' (audit.view or audit.view_scope); audit.view
with audit.export gives every row, otherwise the rows where audit.view_scope and export.create are both in effect, and
a reader whose rights meet nowhere is refused. One audit.export row per export, committed before the first byte."""
import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event as sa_event
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.api.v1.models.query.audit import AuditExportParams, AuditFilterParams
from app.backend.auth.roles.builtin import BUILTIN_ROLES
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.enums.audit import AuditCategory, AuditEvent
from app.backend.enums.events import AUDIT_EVENT_TYPES
from app.backend.enums.general import BuiltinRole, Permissions, UserType
from app.backend.enums.routes import AuditRoutes
from app.backend.models.audit import AuditLog
from app.backend.services.audit import export as audit_export
from app.backend.services.audit.query import EVERYTHING, AuditCriteria
from tests.audit.helpers import add_audit_row, make_auditor
from tests.helpers import assign, builtin_role, make_group, make_post, make_role, make_user

pytestmark = pytest.mark.raw_audit_rows      # rows written by hand (tests/conftest.py events_follow_audit)

ENTRIES = V1.path(AuditRoutes.ROOT)
EXPORT = V1.path(AuditRoutes.EXPORT)
DEVICE = ("ip_address", "user_agent", "session_id", "request_url")
NOW = datetime.now(timezone.utc).replace(microsecond=0)


async def _dataset(db):
    """corps C > brigade B > posts P1, P2; a row at each, at the root and without a scope (a system row)"""
    corps = await make_group(db, name="Corps C", kind="corps")
    brigade = await make_group(db, name="Brigade B", parent_id=corps.id, kind="brigade")
    p1 = await make_post(db, group_id=brigade.id)
    p2 = await make_post(db, group_id=brigade.id)

    async def post_row(post, **columns):
        return await add_audit_row(db, AuditEvent.POST_UPDATE, {"post_name": post.name, "post_code": post.code},
                                   scope=Node.post(post.id), resource_id=post.id, **columns)

    rows = {
        "p1": await post_row(p1, ip_address="10.0.0.1", user_agent="=HYPERLINK(1)", session_id="sess-p1",
                             request_url="http://test/p1", request_id="ab" * 16, user_id=4242,
                             old_values={"name": "Old, \"quoted\""}, new_values={"name": p1.name}),
        "p2": await post_row(p2),
        "b": await add_audit_row(db, AuditEvent.SCOPE_GROUP_UPDATE, {"group_name": "Brigade B", "group_kind": "brigade"},
                                 scope=Node.group(brigade.id), resource_id=brigade.id),
        "root": await add_audit_row(db, AuditEvent.USER_UPDATE, {"username": "nobody"}, scope=ROOT),
        "system": await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Red"}, resource_id=77),
        "old": await add_audit_row(db, None, action="create", resource_type="thing", details={"message": "Made it"}),
    }
    return {"corps": corps, "brigade": brigade, "p1": p1, "p2": p2, "rows": rows}


async def _administrator(db, node: Node):
    """Type administrator with the built-in administrator role at node (every tree permission: audit.view_scope and
    export.create among them)"""
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, user, await builtin_role(db, BuiltinRole.ADMINISTRATOR), node)
    return user


async def _export(client, h, **params):
    response = await client.get(EXPORT, params=params, headers=h)
    assert response.status_code == 200, response.text
    return response


def _lines(response) -> list:
    return [json.loads(line) for line in response.text.splitlines()]


async def _names(client, h, data, **params) -> list:
    """The rows of the dataset in the export, by their names (the audit.export rows of earlier exports left out)"""
    names = {row.id: name for name, row in data["rows"].items()}
    return [names[entry["id"]] for entry in _lines(await _export(client, h, **params)) if entry["id"] in names]


async def _export_rows(session_maker) -> list:
    async with session_maker() as fresh:
        return list((await fresh.exec(select(AuditLog).where(
            col(AuditLog.event) == AuditEvent.AUDIT_EXPORT.code).order_by(col(AuditLog.id)))).all())


# ---------------------------------------------------------------- what is exported

async def test_jsonl_lines_are_the_entries_of_the_list(client, db, headers, monkeypatch):
    data = await _dataset(db)
    h = headers(await make_auditor(db))
    monkeypatch.setattr(audit_export, "EXPORT_CHUNK", 2)           # several chunks
    listed = (await client.get(ENTRIES, params={"page_size": 200}, headers=h)).json()
    assert len(listed) == len(data["rows"])

    response = await _export(client, h)

    assert _lines(response) == listed                              # the same models, newest first
    assert response.text.endswith("\n") and response.text.count("\n") == len(listed)
    by_id = {entry["id"]: entry for entry in _lines(response)}
    assert by_id[data["rows"]["p1"].id]["ip_address"] == "10.0.0.1"      # audit.view: the device fields
    assert by_id[data["rows"]["old"].id]["event"] == "legacy.unknown"
    # with filters: the list's filters, the list's rows
    for params in ({"categories": "structure"}, {"post_ids": data["p1"].id}, {"events": ["tag.create", "user.update"]},
                   {"corps_ids": data["corps"].id}, {"sort_order": "ascending"}, {"success": "true", "resource_ids": 77}):
        listed = (await client.get(ENTRIES, params={"page_size": 200, **params}, headers=h)).json()
        # the export rows written meanwhile are category audit, never structure / at a post: leave them out by id
        ids = {row.id for row in data["rows"].values()}
        assert [e for e in _lines(await _export(client, h, **params)) if e["id"] in ids] == \
            [e for e in listed if e["id"] in ids], params


async def test_the_answer_is_a_file_that_is_never_cached(client, db, headers):
    await _dataset(db)
    h = headers(await make_auditor(db))
    response = await _export(client, h)
    assert response.headers["content-type"] == "application/x-ndjson"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;") and "audit_log_" in disposition and ".jsonl" in disposition
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]
    as_csv = await _export(client, h, format="csv")
    assert as_csv.headers["content-type"] == "text/csv; charset=utf-8"
    assert ".csv" in as_csv.headers["content-disposition"] and as_csv.headers["cache-control"] == "no-store"


async def test_csv_has_a_header_and_one_line_per_entry(client, db, headers, monkeypatch):
    data = await _dataset(db)
    h = headers(await make_auditor(db))
    monkeypatch.setattr(audit_export, "EXPORT_CHUNK", 4)
    listed = (await client.get(ENTRIES, params={"page_size": 200}, headers=h)).json()

    response = await _export(client, h, format="csv")

    rows = list(csv.reader(io.StringIO(response.text, newline="")))
    header, lines = rows[0], rows[1:]
    assert header == ["id", "created_at", "event", "category", "resource_type", "resource_id", "success", "actor_id",
                      "actor_username", "scope_kind", "scope_id", "scope_name", "request_id", "ip_address",
                      "user_agent", "session_id", "request_url", "params", "old_values", "new_values",
                      "workspace_kind", "workspace_id", "workspace_name"]
    assert response.text.count("\r\n") == len(listed) + 1          # RFC 4180 line ends, the header once
    assert [int(line[0]) for line in lines] == [entry["id"] for entry in listed]
    by_id = {int(line[0]): dict(zip(header, line, strict=True)) for line in lines}
    p1 = by_id[data["rows"]["p1"].id]
    entry = next(e for e in listed if e["id"] == data["rows"]["p1"].id)
    assert (p1["event"], p1["category"], p1["success"]) == ("post.update", "structure", "true")
    assert (p1["actor_id"], p1["actor_username"]) == ("4242", "")
    assert (p1["scope_kind"], p1["scope_id"], p1["scope_name"]) == ("post", str(data["p1"].id), data["p1"].name)
    assert p1["created_at"] == entry["created_at"]
    # the JSON columns are JSON texts
    assert json.loads(p1["params"]) == entry["params"]
    assert json.loads(p1["old_values"]) == {"name": "Old, \"quoted\""}
    system = by_id[data["rows"]["system"].id]
    assert (system["scope_kind"], system["scope_id"], system["old_values"], system["actor_id"]) == ("", "", "", "")
    # a text a spreadsheet would run as a formula is defused (a leading apostrophe)
    assert p1["user_agent"] == "'=HYPERLINK(1)"
    assert p1["ip_address"] == "10.0.0.1" and p1["request_url"] == "http://test/p1"


@pytest.mark.parametrize("text", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"])
async def test_csv_defuses_every_formula_lead(client, db, headers, text):
    await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Red"}, user_agent=text)
    response = await _export(client, headers(await make_auditor(db)), format="csv")
    (line,) = list(csv.reader(io.StringIO(response.text, newline="")))[1:]
    assert line[14] == "'" + text


async def test_nothing_to_export(client, db, headers, session_maker):
    h = headers(await make_auditor(db))
    assert (await _export(client, h, events="tag.create")).text == ""
    as_csv = await _export(client, h, events="tag.create", format="csv")
    assert as_csv.text.count("\r\n") == 1 and as_csv.text.startswith("id,created_at,")
    assert [row.params["row_count"] for row in await _export_rows(session_maker)] == [0, 0]


async def test_export_takes_the_filters_of_the_list_and_no_paging(client, db, headers):
    h = headers(await make_auditor(db))
    for params in ({"page": 2}, {"page_size": 10}, {"before_id": 5}, {"sort_by": "id"}, {"format": "xlsx"},
                   {"nonsense": 1}):
        response = await client.get(EXPORT, params=params, headers=h)
        assert response.status_code == 422, params
    # every filter of the list is a filter of the export: one conversion into the criteria
    paging = {"page", "page_size", "sort_by", "before_id"}
    assert set(AuditExportParams.model_fields) == (set(AuditFilterParams.model_fields) - paging) | {"format"}
    for name in set(AuditExportParams.model_fields) - {"format"}:
        assert AuditExportParams.model_fields[name].annotation == AuditFilterParams.model_fields[name].annotation, name


# ---------------------------------------------------------------- the record of an export

async def test_every_export_writes_one_row_before_the_first_byte(client, db, headers, session_maker):
    data = await _dataset(db)
    auditor = await make_auditor(db)
    h = headers(auditor)
    response = await _export(client, h, categories=["structure", "access"], post_ids=data["p1"].id, format="csv")
    (row,) = await _export_rows(session_maker)
    assert row.category == "audit" and row.user_id == auditor.id and row.success is True
    assert row.params == {"export_format": "csv", "row_count": 1, "coverage": "all"}
    assert row.new_values == {"filters": {"categories": ["structure", "access"], "post_ids": [data["p1"].id],
                                          "format": "csv"}}
    assert (row.scope_key, row.scope_post_id, row.scope_group_id) == (None, None, None)     # a system-wide event
    assert row.request_id == response.headers["x-request-id"] and row.session_id is not None
    # the export's own row is not in the file it records, and the next export has it
    assert str(row.id) not in {line.split(",")[0] for line in response.text.splitlines()}
    assert row.id in {entry["id"] for entry in _lines(await _export(client, h))}
    assert len(await _export_rows(session_maker)) == 2


async def test_the_export_event_is_category_audit_and_never_switched_off(client, db, headers, session_maker):
    assert AuditEvent.AUDIT_EXPORT.category is AuditCategory.AUDIT
    assert AuditEvent.AUDIT_EXPORT not in AUDIT_EVENT_TYPES          # no event of the stream follows it
    h = headers(await make_auditor(db))
    await _export(client, h)
    assert len(await _export_rows(session_maker)) == 1


async def test_rows_written_after_the_count_are_not_in_the_file(db, session_maker):
    """The count and the last id are read once, before the audit.export row: the file holds exactly row_count rows"""
    first = await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Red"})
    second = await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Blue"})
    async with session_maker() as session:
        plan = await audit_export.plan_export(session, AuditCriteria(), EVERYTHING, None)
        assert (plan.row_count, plan.max_id) == (2, second.id)
        later = await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "Late"})
        ids = [entry.id for chunk in [c async for c in audit_export.export_chunks(session, plan)] for entry in chunk]
    assert ids == [second.id, first.id] and later.id not in ids


async def test_the_rows_are_read_in_chunks_never_all_at_once(client, db, headers, engine, monkeypatch):
    for index in range(7):
        await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": f"T{index}"})
    h = headers(await make_auditor(db))
    monkeypatch.setattr(audit_export, "EXPORT_CHUNK", 3)
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM audit_logs" in statement and "audit_logs.params" in statement:
            statements.append((statement, parameters))

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await _export(client, h, events="tag.create")
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert len(_lines(response)) == 7
    assert len(statements) == 3                                    # 3 + 3 + 1
    for statement, parameters in statements:
        assert "LIMIT" in statement and 3 in tuple(parameters), statement


# ---------------------------------------------------------------- who may export

async def test_the_auditor_role_exports(client, db, headers):
    assert BUILTIN_ROLES[BuiltinRole.AUDITOR].permissions == {"audit.view", "audit.export"}
    data = await _dataset(db)
    assert sorted(await _names(client, headers(await make_auditor(db)), data)) == sorted(data["rows"])


def _refusal(response, permission: str) -> None:
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["code"] == "permission_required_for_action"
    assert body["required"] == {"all": [], "any": ["audit.export", "export.create"], "at_root": []}
    assert body["missing"] == [permission] and body["permission"] == permission


async def test_a_reader_without_an_export_right_is_refused(client, db, headers, session_maker):
    """Reading the log is not enough: 403 naming the export right the reader lacks, and no audit row"""
    data = await _dataset(db)
    system_reader = await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR)
    await assign(db, system_reader, await make_role(db, [Permissions.AUDIT_VIEW]), ROOT)
    scoped_reader = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, scoped_reader, await make_role(db, [Permissions.AUDIT_VIEW_SCOPE]),
                 Node.group(data["brigade"].id))
    # audit.view_scope at one post, export.create at another: the rights meet nowhere
    apart = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, apart, await make_role(db, [Permissions.AUDIT_VIEW_SCOPE]), Node.post(data["p1"].id))
    await assign(db, apart, await make_role(db, [Permissions.EXPORT_CREATE]), Node.post(data["p2"].id))
    # the system view with the right of the data exports only
    mixed = await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR)
    await assign(db, mixed, await make_role(db, [Permissions.AUDIT_VIEW]), ROOT)
    await assign(db, mixed, await make_role(db, [Permissions.EXPORT_CREATE]), ROOT)
    for reader, permission in ((system_reader, "audit.export"), (scoped_reader, "export.create"),
                               (apart, "export.create"), (mixed, "audit.export")):
        h = headers(reader)
        assert (await client.get(ENTRIES, headers=h)).status_code == 200
        _refusal(await client.get(EXPORT, headers=h), permission)
        # the refusal comes before the filters are looked at
        _refusal(await client.get(EXPORT, params={"post_ids": 999999}, headers=h), permission)
    assert await _export_rows(session_maker) == []


async def test_an_export_right_without_the_view_is_no_reader(client, db, headers, session_maker):
    """The route is the readers': export.create (every analyst holds it) or audit.export alone answers the 403 of
    the list, and route-access does not offer the export; nothing is written"""
    data = await _dataset(db)
    analyst = await make_user(db, user_type=UserType.ANALYST, post_id=data["p1"].id)
    await assign(db, analyst, await builtin_role(db, BuiltinRole.ANALYST), Node.post(data["p1"].id))
    exporter = await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR)
    await assign(db, exporter, await make_role(db, [Permissions.AUDIT_EXPORT]), ROOT)
    for user in (analyst, exporter):
        h = headers(user)
        for url in (ENTRIES, EXPORT):
            response = await client.get(url, headers=h)
            assert response.status_code == 403, response.text
            body = response.json()
            assert body["code"] == "permission_denied"
            assert body["required"] == {"all": [], "any": ["audit.view", "audit.view_scope"], "at_root": []}
    assert await _export_rows(session_maker) == []


async def test_the_scoped_reader_exports_its_rows_without_device_fields(client, db, headers, session_maker):
    data = await _dataset(db)
    admin = await _administrator(db, Node.group(data["brigade"].id))
    h = headers(admin)
    response = await _export(client, h)
    names = {row.id: name for name, row in data["rows"].items()}
    entries = _lines(response)
    assert sorted(names[entry["id"]] for entry in entries) == ["b", "p1", "p2"]
    p1 = next(entry for entry in entries if names[entry["id"]] == "p1")
    assert {key: p1[key] for key in DEVICE} == {key: None for key in DEVICE}
    as_csv = list(csv.reader(io.StringIO((await _export(client, h, format="csv")).text, newline="")))
    assert all(line[13:17] == ["", "", "", ""] for line in as_csv[1:])
    # the row of the export lies at the node that holds what the caller may export: the caller reads it back
    first, second = await _export_rows(session_maker)
    assert first.params == {"export_format": "jsonl", "row_count": 3, "coverage": "limited"}
    assert (first.scope_group_id, first.scope_post_id) == (data["brigade"].id, None)
    assert first.id in {entry["id"] for entry in _lines(await _export(client, h))}
    assert second.params["export_format"] == "csv"


async def test_the_scoped_export_is_where_both_rights_are_in_effect(client, db, headers, session_maker):
    """audit.view_scope over the brigade, export.create at one of its posts: the rows of that post only"""
    data = await _dataset(db)
    reader = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, reader, await make_role(db, [Permissions.AUDIT_VIEW_SCOPE]), Node.group(data["brigade"].id))
    await assign(db, reader, await make_role(db, [Permissions.EXPORT_CREATE]), Node.post(data["p1"].id))
    h = headers(reader)
    assert await _names(client, h, data) == ["p1"]
    (row,) = await _export_rows(session_maker)
    assert (row.scope_post_id, row.params["row_count"], row.params["coverage"]) == (data["p1"].id, 1, "limited")
    # the scope filters follow both rights: p2 is read but not exported
    refused = await client.get(EXPORT, params={"post_ids": data["p2"].id}, headers=h)
    assert refused.status_code == 403 and refused.json()["code"] == "filter_outside_scope"
    assert refused.json()["filter_name"] == "post_ids"
    assert await _names(client, h, data, post_ids=[data["p1"].id, data["p2"].id]) == ["p1"]
    rows = await _export_rows(session_maker)
    assert rows[-1].new_values == {"filters": {"post_ids": [data["p1"].id]}}       # the kept ids only
    assert len(rows) == 2, "a refused export writes no row"


async def test_a_root_grant_of_both_tree_rights_exports_no_system_row(client, db, headers):
    data = await _dataset(db)
    h = headers(await _administrator(db, ROOT))
    assert sorted(await _names(client, h, data)) == ["b", "p1", "p2", "root"]


async def test_scope_filters_of_the_system_reader_follow_the_list(client, db, headers):
    data = await _dataset(db)
    h = headers(await make_auditor(db))
    refused = await client.get(EXPORT, params={"post_ids": 987654}, headers=h)
    assert refused.status_code == 403 and refused.json()["code"] == "filter_outside_scope"
    assert await _names(client, h, data, post_ids=[data["p1"].id, 987654]) == ["p1"]
    assert await _names(client, h, data, created_from=(NOW + timedelta(days=1)).isoformat()) == []
