"""The workspace on audit rows (migration 042, X-Workspace): written as workspace_key next to the scope, shown and
filtered by the log, never naming a node a scoped reader may not name"""
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import AuditRoutes, ObservationRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.audit_settings import AuditSetting
from tests.audit.helpers import add_audit_row
from tests.helpers import give, make_admin, make_dictionary, make_group, make_post, make_user, observation_payload

ENTRIES = V1.path(AuditRoutes.ROOT)
EXPORT = V1.path(AuditRoutes.EXPORT)
CREATE = V1.path(ObservationRoutes.CREATE)
WORK = "X-Workspace"


async def _created(db) -> list:
    rows = (await db.exec(select(AuditLog).where(col(AuditLog.event) == AuditEvent.OBSERVATION_CREATE.code)
                          .order_by(col(AuditLog.id)))).all()
    await db.commit()
    return list(rows)


async def test_an_observation_created_in_a_workspace_writes_it_next_to_the_scope(client, db, headers):
    admin = await make_admin(db)
    brigade = await make_group(db, "Brigade", kind="brigade")
    post = await make_post(db, group_id=brigade.id)
    dictionary = await make_dictionary(db)
    body = observation_payload(post.id, dictionary["signal_type_id"])
    h = headers(admin)
    plain = await client.post(CREATE, json=body, headers=h)
    assert plain.status_code == 200, plain.text
    scoped = await client.post(CREATE, json=body, headers={**h, WORK: f"g:{brigade.id}"})
    assert scoped.status_code == 200, scoped.text
    first, second = await _created(db)
    assert first.workspace_key is None
    assert second.workspace_key == f"g:{brigade.id}" and second.scope_post_id == post.id


async def test_with_the_category_off_there_is_no_row_and_the_request_succeeds(client, db, headers):
    admin = await make_admin(db)
    post = await make_post(db)
    dictionary = await make_dictionary(db)
    db.add(AuditSetting(category="data", enabled=False))
    await db.commit()
    response = await client.post(CREATE, json=observation_payload(post.id, dictionary["signal_type_id"]),
                                 headers={**headers(admin), WORK: "root"})
    assert response.status_code == 200, response.text
    assert await _created(db) == []


@pytest.mark.raw_audit_rows
async def test_the_log_shows_and_filters_by_the_workspace(client, db, headers):
    admin = await make_admin(db)
    group = await make_group(db, "Workspace group")
    home = await make_post(db, "Workspace post")
    elsewhere = await make_post(db, "Where it happened")
    base = {"tag_name": "t"}
    await add_audit_row(db, AuditEvent.TAG_CREATE, base, scope=Node.post(elsewhere.id), workspace_key=f"g:{group.id}")
    await add_audit_row(db, AuditEvent.TAG_CREATE, base, scope=Node.post(elsewhere.id), workspace_key=f"p:{home.id}")
    await add_audit_row(db, AuditEvent.TAG_CREATE, base, scope=Node.post(elsewhere.id), workspace_key="root")
    await add_audit_row(db, AuditEvent.TAG_CREATE, base, scope=Node.post(elsewhere.id))
    h = headers(admin)
    entries = (await client.get(ENTRIES, headers=h)).json()
    assert [entry["workspace"] for entry in entries] == [
        None, {"kind": "root", "id": None, "name": entries[1]["workspace"]["name"]},
        {"kind": "post", "id": home.id, "name": "Workspace post"},
        {"kind": "group", "id": group.id, "name": "Workspace group"}]
    assert all(entry["scope"]["id"] == elsewhere.id for entry in entries)
    by_group = (await client.get(ENTRIES, params={"workspace_group_ids": group.id}, headers=h)).json()
    assert [entry["workspace"]["id"] for entry in by_group] == [group.id]
    by_post = (await client.get(ENTRIES, params={"workspace_post_ids": [home.id, 999999]}, headers=h)).json()
    assert [entry["workspace"]["id"] for entry in by_post] == [home.id]
    both = await client.get(ENTRIES, params={"workspace_group_ids": group.id, "workspace_post_ids": home.id}, headers=h)
    assert both.json() == []
    one = await client.get(V1.path(AuditRoutes.ENTRY_BY_ID, audit_id=entries[3]["id"]), headers=h)
    assert one.json()["workspace"]["name"] == "Workspace group"


@pytest.mark.raw_audit_rows
async def test_a_scoped_reader_is_never_told_a_foreign_workspace(client, db, headers):
    mine = await make_post(db, "Mine")
    foreign = await make_post(db, "Foreign post")
    foreign_group = await make_group(db, "Foreign group")
    named = await make_post(db, "Also mine")
    reader = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, reader, [P.AUDIT_VIEW_SCOPE, P.POST_VIEW], Node.post(mine.id))
    await give(db, reader, [P.AUDIT_VIEW_SCOPE, P.POST_VIEW], Node.post(named.id))
    base = {"tag_name": "t"}
    await add_audit_row(db, AuditEvent.TAG_CREATE, base, scope=Node.post(mine.id), workspace_key=f"p:{foreign.id}")
    await add_audit_row(db, AuditEvent.TAG_CREATE, base, scope=Node.post(mine.id), workspace_key=f"g:{foreign_group.id}")
    await add_audit_row(db, AuditEvent.TAG_CREATE, base, scope=Node.post(mine.id), workspace_key=f"p:{named.id}")
    h = headers(reader)
    entries = (await client.get(ENTRIES, headers=h)).json()
    assert len(entries) == 3
    shown = [entry["workspace"] for entry in entries]
    assert shown == [{"kind": "post", "id": named.id, "name": "Also mine"}, None, None]
    assert "Foreign" not in str(entries)
    # a filter never locates the hidden ones: the ids outside the rights are dropped, none inside is 403
    refused = await client.get(ENTRIES, params={"workspace_post_ids": foreign.id}, headers=h)
    assert refused.status_code == 403 and refused.json()["code"] == "filter_outside_scope"
    assert refused.json()["filter_name"] == "workspace_post_ids"
    refused = await client.get(ENTRIES, params={"workspace_group_ids": foreign_group.id}, headers=h)
    assert refused.status_code == 403 and refused.json()["filter_name"] == "workspace_group_ids"
    kept = await client.get(ENTRIES, params={"workspace_post_ids": [foreign.id, named.id]}, headers=h)
    assert [entry["workspace"]["id"] for entry in kept.json()] == [named.id]


@pytest.mark.raw_audit_rows
async def test_the_csv_export_has_the_workspace_columns(client, db, headers):
    admin = await make_admin(db)
    group = await make_group(db, "Export group")
    await add_audit_row(db, AuditEvent.TAG_CREATE, {"tag_name": "t"}, workspace_key=f"g:{group.id}")
    response = await client.get(EXPORT, params={"format": "csv"}, headers=headers(admin))
    assert response.status_code == 200, response.text
    lines = response.text.splitlines()
    header = lines[0].split(",")
    assert header[-3:] == ["workspace_kind", "workspace_id", "workspace_name"]
    row = next(line for line in lines[1:] if "tag.create" in line)
    assert row.split(",")[-3:] == ["group", str(group.id), "Export group"]


async def test_named_groups_agree_with_node_named():
    from app.backend.auth.access_control import AccessControlService
    from app.backend.auth.context import AuthContext
    from app.backend.auth.tree.scope import Grant, ScopeTree
    from app.backend.models.user import User
    from app.backend.services.audit.query import named_workspaces
    tree = ScopeTree(group_parent={1: None, 2: 1, 3: 1, 4: None, 5: 4}, archived_groups=frozenset({3}),
                     post_group={10: 2, 11: 5}, archived_posts=frozenset())
    for node, permissions in ((Node.group(2), {P.AUDIT_VIEW_SCOPE.value}), (Node.group(1), {P.SCOPE_GROUP_VIEW.value}),
                              (Node.post(11), {P.AUDIT_VIEW_SCOPE.value}), (Node.group(4), {P.AUDIT_VIEW_SCOPE.value,
                                                                                            P.SCOPE_GROUP_VIEW.value})):
        auth = AuthContext(user=User(), grants=(Grant(1, "r", "R", False, node, frozenset(permissions)),), tree=tree)
        _, groups = named_workspaces(auth)
        assert groups == frozenset(group_id for group_id in tree.group_parent if AccessControlService.node_named(
            auth, Node.group(group_id), P.AUDIT_VIEW_SCOPE)), node


async def test_the_export_names_workspaces_by_the_rights_of_its_rows_and_filters():
    """audit.view_scope alone is not enough to be told a workspace in the export: export.create must be in effect too
    (the rights narrow_scope_filters and the rows use), so naming, filters and rows agree"""
    from app.backend.auth.access_control import AccessControlService
    from app.backend.auth.context import AuthContext
    from app.backend.auth.tree.scope import Grant, ScopeTree
    from app.backend.models.user import User
    from app.backend.services.audit.export import SCOPED_EXPORT, export_visibility
    from app.backend.services.audit.query import named_workspaces, visibility_of
    tree = ScopeTree(group_parent={1: None, 2: 1, 3: 1, 4: None}, archived_groups=frozenset(),
                     post_group={10: 2, 11: 3, 12: 4}, archived_posts=frozenset())
    grants = (Grant(1, "r", "R", False, Node.group(1), frozenset({P.AUDIT_VIEW_SCOPE.value}), assignment_id=1),
              Grant(2, "r2", "R2", False, Node.group(2), frozenset({P.EXPORT_CREATE.value}), assignment_id=2))
    auth = AuthContext(user=User(), grants=grants, tree=tree)
    posts, groups = named_workspaces(auth, SCOPED_EXPORT)
    assert posts == frozenset({10})                       # view_scope at group 1 reaches 10 and 11; export.create only 10
    assert groups == frozenset(group_id for group_id in tree.group_parent if all(
        AccessControlService.node_named(auth, Node.group(group_id), right) for right in SCOPED_EXPORT))
    assert export_visibility(auth).named_posts == posts and export_visibility(auth).named_groups == groups
    assert visibility_of(auth).named_posts == frozenset({10, 11})        # the list names by view_scope alone
