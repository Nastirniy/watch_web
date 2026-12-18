"""The read-only report of users whose type's base role is not held at their home node
(auth/roles/integrity.base_roles_away_from_home, `python -m app.backend.cli.authz_report --base-roles`)."""
import pytest
from sqlmodel import col, func, select

from app.backend.auth.roles.integrity import BaseRoleAway, base_roles_away_from_home
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.cli.authz_report import base_roles_lines, main
from app.backend.enums.general import BuiltinRole, UserType
from app.backend.models.audit import AuditLog
from app.backend.models.role_assignment import RoleAssignment
from tests.helpers import assign, builtin_role, make_admin, make_group, make_post, make_role, make_user


async def test_the_report_lists_users_without_the_base_role_at_home(db):
    group = await make_group(db, name="Brigade", kind="group")
    p1, p2 = await make_post(db), await make_post(db)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    viewer = await builtin_role(db, BuiltinRole.VIEWER)
    administrator = await builtin_role(db, BuiltinRole.ADMINISTRATOR)

    at_home = await make_user(db, user_type=UserType.OPERATOR, post_id=p1.id)
    await assign(db, at_home, operator, Node.post(p1.id))
    at_group = await make_user(db, user_type=UserType.OPERATOR, home_group_id=group.id)
    await assign(db, at_group, operator, Node.group(group.id))
    homeless = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, homeless, administrator, ROOT)
    await make_admin(db, post_id=p1.id)                          # an at_root base role never follows the home

    moved_before = await make_user(db, user_type=UserType.OPERATOR, post_id=p2.id)     # the role left at p1
    await assign(db, moved_before, operator, Node.post(p1.id))
    await assign(db, moved_before, operator, ROOT)
    other_role = await make_user(db, user_type=UserType.OPERATOR, home_group_id=group.id)
    await assign(db, other_role, viewer, Node.group(group.id))   # a built-in role, not the type's
    await assign(db, other_role, await make_role(db, []), Node.group(group.id))
    archived = await make_user(db, user_type=UserType.VIEWER)    # no home: the base role belongs at the root
    await assign(db, archived, viewer, Node.post(p1.id))
    archived.is_deleted = True
    archived.is_active = False
    db.add(archived)
    await db.commit()

    before = (await db.exec(select(func.count()).select_from(RoleAssignment))).one()
    away = await base_roles_away_from_home(db)
    assert away == (
        BaseRoleAway(moved_before.id, moved_before.username, "operator", f"p:{p2.id}", "operator",
                     (f"p:{p1.id}", "root"), True, False),
        BaseRoleAway(other_role.id, other_role.username, "operator", f"g:{group.id}", "operator", (), True, False),
        BaseRoleAway(archived.id, archived.username, "viewer", "root", "viewer", (f"p:{p1.id}",), False, True),
    )
    # read-only: no assignment and no audit row written
    assert (await db.exec(select(func.count()).select_from(RoleAssignment))).one() == before
    assert (await db.exec(select(func.count()).select_from(AuditLog).where(col(AuditLog.action) != "x"))).one() == 0

    assert base_roles_lines(away) == [
        "authz_report --base-roles: 3 user(s) without the base role of their type at their home node",
        f"user {moved_before.id} {moved_before.username}: type operator, home p:{p2.id}, base role operator held at "
        f"p:{p1.id}, root",
        f"user {other_role.id} {other_role.username}: type operator, home g:{group.id}, base role operator held at "
        "nowhere",
        f"user {archived.id} {archived.username}: type viewer, home root, base role viewer held at p:{p1.id}, "
        "inactive, archived",
    ]
    assert base_roles_lines(()) == [
        "authz_report --base-roles: 0 user(s) without the base role of their type at their home node"]


def test_base_roles_reads_only_the_database_of_the_settings():
    for argv in (["--base-roles", "--url", "sqlite://"], ["--base-roles", "--v3"]):
        with pytest.raises(SystemExit) as refused:
            main(argv)
        assert refused.value.code == 2
