"""The permanent delete of a role: what the audit row copies, refusals that write nothing, who counts as stranded,
and delete_role_rows called directly"""
from datetime import datetime

import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.roles.delete import delete_role_rows
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import BuiltinRole, Permissions, UserType
from app.backend.enums.routes import RoleRoutes
from app.backend.errors.coded import CodedError
from app.backend.models.audit import AuditLog
from app.backend.models.role import Role, RolePermission
from app.backend.models.role_assignment import RoleAssignment
from app.backend.models.system_role_assignment import SystemRoleAssignment
from tests.helpers import assign, builtin_role, make_admin, make_post, make_role, make_user

ROLE = V1.path(RoleRoutes.ROLE_BY_ID)
ARCHIVE = V1.path(RoleRoutes.ROLE_ARCHIVE)


async def _archived_holder(db, role, node, *, keeps=None):
    """An archived user holding the role at node; keeps = (role, node) of another assignment it keeps"""
    user = await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR)
    await assign(db, user, role, node)
    if keeps is not None:
        await assign(db, user, *keeps)
    user.is_deleted = True
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _archive(client, headers, admin, role):
    response = await client.post(ARCHIVE.format(role_id=role.id), headers=headers(admin))
    assert response.status_code == 200, response.text


async def _state(db, role_id):
    return {
        "role": (await db.exec(select(Role.id).where(col(Role.id) == role_id))).all(),
        "permissions": (await db.exec(select(RolePermission.permission_id).where(col(RolePermission.role_id) == role_id))).all(),
        "assignments": (await db.exec(select(RoleAssignment.id).where(col(RoleAssignment.role_id) == role_id))).all(),
        "system": (await db.exec(select(SystemRoleAssignment.id).where(col(SystemRoleAssignment.role_id) == role_id))).all(),
        "audit": (await db.exec(select(AuditLog.id).where(col(AuditLog.action) == "delete"))).all(),
    }


async def test_delete_role_audit_copy_is_complete(client, db, headers):
    post = await make_post(db)
    admin = await make_admin(db)
    role = await make_role(db, [Permissions.GUIDE_CREATE], name="system_temporary")
    keeps = (await make_role(db, [Permissions.TAG_VIEW]), Node.post(post.id))
    holders = [await _archived_holder(db, role, ROOT, keeps=keeps) for _ in range(2)]
    await _archive(client, headers, admin, role)
    before = [row.model_dump() for row in (await db.exec(
        select(SystemRoleAssignment).where(col(SystemRoleAssignment.role_id) == role.id)
        .order_by(col(SystemRoleAssignment.id)))).all()]
    assert [row["user_id"] for row in before] == [holder.id for holder in holders]

    deleted = await client.delete(ROLE.format(role_id=role.id), headers=headers(admin))
    assert deleted.status_code == 204, deleted.text
    log = (await db.exec(select(AuditLog).where(
        col(AuditLog.resource_type) == "role", col(AuditLog.resource_id) == role.id, col(AuditLog.action) == "delete"))).one()
    copied = log.old_values["system_assignments"]
    assert [set(row) for row in copied] == [set(SystemRoleAssignment.__table__.columns.keys())] * 2
    assert [{**row, "created_at": datetime.fromisoformat(row["created_at"])} for row in copied] == before
    assert log.old_values["assignments"] == []
    assert log.old_values["permissions"] == ["guide.create"]


async def test_delete_role_refusal_writes_nothing(client, db, headers):
    post = await make_post(db)
    admin = await make_admin(db)

    live = await make_role(db, [Permissions.TAG_VIEW])
    active_holder = await make_role(db, [Permissions.TAG_VIEW])
    await assign(db, await make_user(db), active_holder, Node.post(post.id))
    tree_stranded = await make_role(db, [Permissions.TAG_VIEW])
    await _archived_holder(db, tree_stranded, Node.post(post.id))
    system_stranded = await make_role(db, [Permissions.GUIDE_CREATE])
    await _archived_holder(db, system_stranded, ROOT)
    builtin = await builtin_role(db, BuiltinRole.ADMINISTRATOR)

    cases = [
        (live, False, 409, "role_delete_requires_archive"),
        (active_holder, True, 409, "role_has_active_users"),
        (tree_stranded, True, 409, "last_assignment_required"),
        (system_stranded, True, 409, "last_assignment_required"),
        (builtin, False, 409, "builtin_role_not_deletable"),
    ]
    for role, archive_first, status_code, code in cases:
        if archive_first:
            await _archive(client, headers, admin, role)
        before = await _state(db, role.id)
        refused = await client.delete(ROLE.format(role_id=role.id), headers=headers(admin))
        assert (refused.status_code, refused.json()["code"]) == (status_code, code), refused.text
        assert await _state(db, role.id) == before, code
        assert before["audit"] == []


async def test_delete_role_archived_holder_with_other_system_role_is_not_stranded(client, db, headers):
    post = await make_post(db)
    admin = await make_admin(db)

    # (a) a tree role: its archived holder keeps only an assignment of the other kind (a system role)
    tree_role = await make_role(db, [Permissions.TAG_VIEW])
    kept_system = await make_role(db, [Permissions.GUIDE_CREATE])
    holder = await _archived_holder(db, tree_role, Node.post(post.id), keeps=(kept_system, ROOT))
    await _archive(client, headers, admin, tree_role)
    assert (await client.delete(ROLE.format(role_id=tree_role.id), headers=headers(admin))).status_code == 204
    left = (await db.exec(select(SystemRoleAssignment.role_id).where(col(SystemRoleAssignment.user_id) == holder.id))).all()
    assert left == [kept_system.id]

    # (b) a system role: its archived holder keeps another system role
    system_role = await make_role(db, [Permissions.GUIDE_CREATE])
    other_system = await make_role(db, [Permissions.GUIDE_UPDATE])
    holder = await _archived_holder(db, system_role, ROOT, keeps=(other_system, ROOT))
    await _archive(client, headers, admin, system_role)
    assert (await client.delete(ROLE.format(role_id=system_role.id), headers=headers(admin))).status_code == 204
    left = (await db.exec(select(SystemRoleAssignment.role_id).where(col(SystemRoleAssignment.user_id) == holder.id))).all()
    assert left == [other_system.id]


async def test_delete_role_rows_returns_the_copy_and_removes_rows(db):
    post = await make_post(db)
    role = await make_role(db, [Permissions.TAG_VIEW, Permissions.POST_VIEW], name="to_remove")
    keeps = (await make_role(db, [Permissions.TAG_VIEW]), Node.post(post.id))
    holder = await _archived_holder(db, role, Node.post(post.id), keeps=keeps)
    role.is_deleted = True
    db.add(role)
    await db.commit()
    await db.refresh(role)
    role_id = role.id

    deletion = await delete_role_rows(db, role, "someone")
    assert set(deletion.old_values) >= {"id", "name", "kind", "permissions", "assigned_archived_users",
                                        "assignments", "system_assignments"}
    assert deletion.old_values["permissions"] == ["post.view", "tag.view"]
    assert deletion.old_values["assigned_archived_users"] == [{"id": holder.id, "username": holder.username}]
    assert [row["user_id"] for row in deletion.old_values["assignments"]] == [holder.id]
    assert deletion.old_values["system_assignments"] == []
    # removed inside the open transaction, nothing committed by the function
    state = await _state(db, role_id)
    assert state["role"] == [] and state["permissions"] == [] and state["assignments"] == []
    await db.rollback()
    assert (await _state(db, role_id))["role"] == [role_id]


async def test_delete_role_rows_raises_coded_errors_in_order(db):
    admin_role = await builtin_role(db, BuiltinRole.ADMINISTRATOR)
    with pytest.raises(CodedError) as live:
        await delete_role_rows(db, admin_role, "someone")
    assert live.value.code == ErrorCode.BUILTIN_ROLE_NOT_DELETABLE, "a live built-in role is not 'requires archive'"
    admin_role.is_deleted = True
    with pytest.raises(CodedError) as archived:
        await delete_role_rows(db, admin_role, "someone")
    assert archived.value.code == ErrorCode.BUILTIN_ROLE_NOT_DELETABLE
    await db.rollback()

    plain = await make_role(db, [Permissions.TAG_VIEW])
    with pytest.raises(CodedError) as not_archived:
        await delete_role_rows(db, plain, "someone")
    assert not_archived.value.code == ErrorCode.ROLE_DELETE_REQUIRES_ARCHIVE
