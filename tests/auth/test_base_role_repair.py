"""python -m app.backend.cli.base_roles: the base role of the users `authz_report --base-roles` lists goes to their
home (owner 2026-12-18, option b), audited and published as a home move writes it (auth/roles/base_role_repair.py)."""
import pytest
from sqlmodel import col, func, select

from app.backend.auth.roles.base_role_repair import RepairStatus, repair_base_roles, repair_user
from app.backend.auth.roles.integrity import BaseRoleAway, base_roles_away_from_home
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.cli.base_roles import outcome_line, summary_line
from app.backend.config import settings
from app.backend.enums.general import BuiltinRole, UserType
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.role_assignment import RoleAssignment
from tests.auth.helpers import sql_statements
from tests.helpers import assign, builtin_role, make_admin, make_group, make_post, make_user


@pytest.fixture
def events_on(monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)


async def _run(session_maker, apply):
    return [outcome async for outcome in repair_base_roles(session_maker, apply)]


async def _held(db, user_id):
    return sorted((await db.exec(select(RoleAssignment.scope_key).where(col(RoleAssignment.user_id) == user_id))).all())


async def _count(db, model):
    return (await db.exec(select(func.count()).select_from(model))).one()


async def _operator(db, post, held_at=()):
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    user = await make_user(db, user_type=UserType.OPERATOR, post_id=post.id)
    for node in held_at:
        await assign(db, user, operator, node)
    return user


async def test_a_dry_run_writes_nothing(db, session_maker, events_on):
    p1, p2 = await make_post(db), await make_post(db)
    user = await _operator(db, p2, [Node.post(p1.id)])
    counts = [await _count(db, model) for model in (RoleAssignment, AuditLog, OutboxEvent)]

    (outcome,) = await _run(session_maker, apply=False)
    assert outcome.status is RepairStatus.PLANNED
    assert outcome_line(outcome) == (
        f"user {user.id} {user.username}: type operator, home p:{p2.id}, role operator, held at p:{p1.id}: "
        f"would give operator at p:{p2.id}, remove it at p:{p1.id}")
    assert summary_line([outcome], apply=False).startswith("dry run: 1 user(s) to fix")
    assert [await _count(db, model) for model in (RoleAssignment, AuditLog, OutboxEvent)] == counts
    assert await _held(db, user.id) == [f"p:{p1.id}"]


async def test_a_role_at_the_earlier_home_moves_to_the_home_audited_and_published(db, session_maker, events_on):
    p1, p2 = await make_post(db), await make_post(db)
    user = await _operator(db, p2, [Node.post(p1.id)])
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    (old_id,) = (await db.exec(select(RoleAssignment.id).where(col(RoleAssignment.user_id) == user.id))).all()

    (outcome,) = await _run(session_maker, apply=True)
    assert outcome.status is RepairStatus.FIXED and outcome.note == ""
    assert outcome_line(outcome).endswith(f"fixed (give operator at p:{p2.id}, remove it at p:{p1.id})")
    assert await _held(db, user.id) == [f"p:{p2.id}"]

    rows = {row.event: row for row in (await db.exec(select(AuditLog).where(
        col(AuditLog.event).in_(["role_assignment.create", "role_assignment.delete"])))).all()}
    created, removed = rows["role_assignment.create"], rows["role_assignment.delete"]
    assert (created.user_id, created.scope_key) == (None, f"p:{p2.id}")
    assert created.params == {"username": user.username, "role_name": operator.name, "node_name": p2.name,
                              "via": "base_roles"}
    assert created.new_values["role_id"] == operator.id and created.new_values["created_by"] is None
    assert (removed.user_id, removed.scope_key, removed.resource_id) == (None, f"p:{p1.id}", old_id)
    assert removed.params == {"username": user.username, "role_name": operator.name, "node_name": p1.name,
                              "via": "base_roles"}
    assert removed.old_values["id"] == old_id
    # no user.update: nothing of the user row changed but its time
    assert await _count(db, AuditLog) == 2
    events = [(row.type, row.scope_key, row.user_id) for row in (await db.exec(
        select(OutboxEvent).order_by(col(OutboxEvent.id)))).all()]
    assert events == [("user.changed", f"p:{p2.id}", user.id)]


async def test_a_role_held_nowhere_is_given_at_home(db, session_maker, events_on):
    group = await make_group(db, kind="group")
    viewer = await builtin_role(db, BuiltinRole.VIEWER)
    user = await make_user(db, user_type=UserType.VIEWER, home_group_id=group.id)
    other = await make_user(db, user_type=UserType.VIEWER)
    await assign(db, other, viewer, ROOT)           # keeps another assignment: not listed
    (outcome,) = await _run(session_maker, apply=True)
    assert outcome.away.user_id == user.id and outcome.status is RepairStatus.FIXED
    assert await _held(db, user.id) == [f"g:{group.id}"]
    assert await _count(db, AuditLog) == 1          # a create only
    assert [row.type for row in (await db.exec(select(OutboxEvent))).all()] == ["user.changed"]


async def test_a_role_at_two_other_nodes_is_given_at_home_and_both_stay(db, session_maker):
    p1, p2, p3 = await make_post(db), await make_post(db), await make_post(db)
    user = await _operator(db, p3, [Node.post(p1.id), Node.post(p2.id)])
    (outcome,) = await _run(session_maker, apply=True)
    assert outcome.status is RepairStatus.FIXED
    assert outcome.note == f"operator is held at 2 other nodes (p:{p1.id}, p:{p2.id}): none of them removed"
    assert await _held(db, user.id) == sorted([f"p:{p1.id}", f"p:{p2.id}", f"p:{p3.id}"])
    assert await _count(db, AuditLog) == 1
    assert summary_line([outcome], apply=True) == "fixed: 1, skipped: 0, notes: 1"


async def test_at_root_types_and_users_already_fixed_are_never_touched(db, session_maker):
    p1 = await make_post(db)
    await make_admin(db, post_id=p1.id)
    await _operator(db, p1, [Node.post(p1.id)])
    before = await _count(db, RoleAssignment)
    assert await _run(session_maker, apply=True) == []
    assert await _count(db, RoleAssignment) == before and await _count(db, AuditLog) == 0


async def test_an_archived_and_a_deactivated_user_are_fixed_too(db, session_maker):
    p1, p2 = await make_post(db), await make_post(db)
    archived = await _operator(db, p2, [Node.post(p1.id)])
    inactive = await _operator(db, p2, [Node.post(p1.id)])
    archived.is_deleted, archived.is_active, inactive.is_active = True, False, False
    db.add_all([archived, inactive])
    await db.commit()
    outcomes = await _run(session_maker, apply=True)
    assert [o.status for o in outcomes] == [RepairStatus.FIXED, RepairStatus.FIXED]
    assert await _held(db, archived.id) == [f"p:{p2.id}"] and await _held(db, inactive.id) == [f"p:{p2.id}"]


async def test_a_second_apply_finds_nothing(db, session_maker):
    p1, p2 = await make_post(db), await make_post(db)
    await _operator(db, p2, [Node.post(p1.id)])
    assert len(await _run(session_maker, apply=True)) == 1
    audits = await _count(db, AuditLog)
    assert await _run(session_maker, apply=True) == []
    assert await _count(db, AuditLog) == audits
    assert await base_roles_away_from_home(db) == ()


async def test_a_user_changed_since_the_report_is_skipped_with_the_reason(db, session_maker):
    p1, p2, p3 = await make_post(db), await make_post(db), await make_post(db)
    user = await _operator(db, p2, [Node.post(p1.id)])
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    stale = BaseRoleAway(user.id, user.username, "operator", f"p:{p2.id}", "operator", (f"p:{p1.id}",), True, False)

    user.post_id = p3.id                            # moved after the report
    db.add(user)
    await db.commit()
    moved = await repair_user(session_maker, stale, operator.id)
    assert moved.status is RepairStatus.SKIPPED and moved.text == f"the home is now p:{p3.id}, not p:{p2.id}"

    user.post_id = p2.id                            # back home, and the role is there meanwhile
    db.add(user)
    await db.commit()
    await assign(db, user, operator, Node.post(p2.id))
    there = await repair_user(session_maker, stale, operator.id)
    assert there.status is RepairStatus.SKIPPED and there.text == f"operator is held at p:{p2.id} now"
    assert await _held(db, user.id) == sorted([f"p:{p1.id}", f"p:{p2.id}"]) and await _count(db, AuditLog) == 0


async def test_the_write_takes_the_locks_of_a_home_move_in_their_order(db, session_maker, engine):
    p1, p2 = await make_post(db), await make_post(db)
    await _operator(db, p2, [Node.post(p1.id)])
    seen, stop = sql_statements(engine)
    try:
        assert len(await _run(session_maker, apply=True)) == 1
    finally:
        stop()
    at = next(i for i, statement in enumerate(seen) if statement.startswith("INSERT INTO role_assignments"))
    begin = max((i for i in range(at) if seen[i] in ("COMMIT", "ROLLBACK")), default=-1) + 1
    write = seen[begin:at]
    assert write[0].startswith("SELECT roles.id") and "roles.builtin_key = ?" in write[0], write   # administrators
    assert write[1].startswith("SELECT posts.id"), write                                           # the home node
    assert write[2].startswith("SELECT users.id, users.is_deleted FROM users WHERE users.id = ?"), write   # the user row
    assert any("FROM role_assignments" in statement for statement in write[3:]), write
    # then the assignments, their roles (the base role included) and only then the user entity
    kinds = ["assignments" if "FROM role_assignments" in s else "roles" if s.startswith("SELECT roles.id FROM roles WHERE roles.id IN")
             else "user" if "users.username_alias" in s and "FROM users WHERE users.id = ?" in s else "other"
             for s in write[3:]]
    assert kinds.index("assignments") < kinds.index("roles") < kinds.index("user"), write
