"""A home move (PATCH /users/{id} with post_id or home_group_id that changes the home) takes the base role of the
user's type from the old home node to the new one (owner, 2026-12-10): the assignment of the type's built-in tree base
role at the old home is removed and given at the new home, in the transaction of the move. Roles given by hand stay,
an at_root base role and the system base roles stay."""
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.roles.builtin import OPERATOR, SENIOR_OPERATOR, VIEW
from app.backend.auth.roles.integrity import administrator_types, is_administrator
from app.backend.auth.roles.user_types import USER_TYPES
from app.backend.auth.tree.scope import Node
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import BuiltinRole, UserType
from app.backend.enums.general import Permissions as P
from app.backend.enums.routes import PostRoutes, UserRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.role_assignment import RoleAssignment
from app.backend.models.system_role_assignment import SystemRoleAssignment
from tests.helpers import assign, builtin_role, give, make_admin, make_role, make_user
from tests.users.helpers import make_node_administrator, make_typed_user, make_unit_tree, tree_assignments


@pytest.fixture
def events_on(monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)


def _user(user_id: int) -> str:
    return V1.path(UserRoutes.USER_BY_ID, user_id=user_id)


async def _audit(db, event: AuditEvent) -> list:
    return list((await db.exec(select(AuditLog).where(col(AuditLog.event) == event.code)
                               .order_by(col(AuditLog.id)))).all())


async def test_the_base_role_follows_every_kind_of_home_move(client, db, headers):
    """post -> post, post -> group, group -> group, group -> post: the operator base role is where the home is"""
    corps, brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    assert await tree_assignments(db, target.id) == [(operator.id, f"p:{p1.id}")]
    for form, key in (
            ({"post_id": str(p2.id)}, f"p:{p2.id}"),
            ({"home_group_id": str(brigade.id)}, f"g:{brigade.id}"),
            ({"home_group_id": str(corps.id)}, f"g:{corps.id}"),
            ({"post_id": str(p1.id)}, f"p:{p1.id}"),
    ):
        moved = await client.patch(_user(target.id), headers=headers(caller), data=form)
        assert moved.status_code == 200, moved.text
        assert await tree_assignments(db, target.id) == [(operator.id, key)], form
    # the assignment list of the user shows it at the new home
    listed = await client.get(V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=target.id), headers=headers(caller))
    assert [(item["role"]["id"], item["scope"]) for item in listed.json()] == [
        (operator.id, {"kind": "post", "id": p1.id, "name": p1.name})]


async def test_roles_given_by_hand_stay_where_they_are(client, db, headers):
    corps, _brigade, _plain, (p1, p2, p0, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    viewer = await builtin_role(db, BuiltinRole.VIEWER)
    custom = await make_role(db, [P.OBSERVATION_VIEW])
    await assign(db, target, custom, Node.post(p1.id))         # another role at the old home
    await assign(db, target, viewer, Node.post(p1.id))         # a built-in role that is not the type's base role
    await assign(db, target, operator, Node.post(p0.id))       # the base role given by hand at another node
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"post_id": str(p2.id)})
    assert moved.status_code == 200, moved.text
    assert sorted(await tree_assignments(db, target.id)) == sorted([
        (custom.id, f"p:{p1.id}"), (viewer.id, f"p:{p1.id}"), (operator.id, f"p:{p0.id}"), (operator.id, f"p:{p2.id}"),
    ])


async def test_a_base_role_already_held_at_the_new_home_is_kept_once(client, db, headers):
    corps, _brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    kept = await assign(db, target, operator, Node.post(p2.id))
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"post_id": str(p2.id)})
    assert moved.status_code == 200, moved.text
    rows = (await db.exec(select(RoleAssignment.id, RoleAssignment.scope_key)
                          .where(col(RoleAssignment.user_id) == target.id))).all()
    assert [tuple(row) for row in rows] == [(kept.id, f"p:{p2.id}")]
    # the removal is audited, nothing was created
    (removed,) = await _audit(db, AuditEvent.ROLE_ASSIGNMENT_DELETE)
    assert removed.scope_key == f"p:{p1.id}" and removed.old_values["scope_key"] == f"p:{p1.id}"
    assert await _audit(db, AuditEvent.ROLE_ASSIGNMENT_CREATE) == []
    (update,) = await _audit(db, AuditEvent.USER_UPDATE)
    (entry,) = update.new_values["moved_assignments"]
    assert entry["before"]["scope_key"] == f"p:{p1.id}" and entry["merged_into"] == kept.id and "after" not in entry


async def test_the_same_home_again_moves_nothing(client, db, headers):
    corps, brigade, _plain, (p1, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    at_post = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    at_group = await make_typed_user(db, UserType.OPERATOR, home_group_id=brigade.id)
    for target, form in ((at_post, {"post_id": str(p1.id)}), (at_group, {"home_group_id": str(brigade.id)})):
        before = (await db.exec(select(RoleAssignment.id).where(col(RoleAssignment.user_id) == target.id))).all()
        again = await client.patch(_user(target.id), headers=headers(caller), data=form)
        assert again.status_code == 200, again.text
        assert (await db.exec(select(RoleAssignment.id).where(col(RoleAssignment.user_id) == target.id))).all() == before
    assert await _audit(db, AuditEvent.ROLE_ASSIGNMENT_DELETE) == []
    (first, second) = await _audit(db, AuditEvent.USER_UPDATE)
    assert "moved_assignments" not in first.new_values and "moved_assignments" not in second.new_values


async def test_a_base_role_that_is_not_at_the_old_home_is_left_alone(client, db, headers):
    """Only the assignment at the old home is the base role of the home: one left elsewhere (a user moved before
    this rule, or a role given by hand) reads as given by hand"""
    corps, _brigade, _plain, (p1, p2, p0, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_user(db, user_type=UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    await assign(db, target, operator, Node.post(p0.id))
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"post_id": str(p2.id)})
    assert moved.status_code == 200, moved.text
    assert await tree_assignments(db, target.id) == [(operator.id, f"p:{p0.id}")]


async def test_a_user_without_a_home_takes_the_base_role_from_the_root(client, db, headers):
    """The home node of a user without a home is the root (auth/tree/scope.home_node): the base role given there at the
    create follows the first home"""
    _corps, brigade, _plain, _posts = await make_unit_tree(db)
    caller = await make_admin(db)
    target = await make_typed_user(db, UserType.ADMINISTRATOR)
    administrator = await builtin_role(db, BuiltinRole.ADMINISTRATOR)
    assert await tree_assignments(db, target.id) == [(administrator.id, "root")]
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"home_group_id": str(brigade.id)})
    assert moved.status_code == 200, moved.text
    assert await tree_assignments(db, target.id) == [(administrator.id, f"g:{brigade.id}")]


def test_no_type_of_an_effective_administrator_has_a_base_role_that_moves():
    """The last-administrator guard has no part in a home move while this holds: an effective administrator needs
    the built-in administrator role at the root, and the only assignment a home move takes from the root is a tree
    base role that is not at_root, of a user without a home"""
    for user_type in administrator_types():
        assert USER_TYPES[UserType(user_type)].tree_base.at_root, user_type


async def test_the_base_roles_of_a_system_administrator_stay_at_the_root(client, db, headers):
    _corps, brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    caller = await make_admin(db)
    administrator = await builtin_role(db, BuiltinRole.ADMINISTRATOR)
    for target, form in ((await make_admin(db, post_id=p1.id), {"post_id": str(p2.id)}),
                         (await make_admin(db), {"home_group_id": str(brigade.id)}),
                         (caller, {"post_id": str(p1.id)})):                    # the last check: the caller itself
        system_before = (await db.exec(select(SystemRoleAssignment.id)
                                       .where(col(SystemRoleAssignment.user_id) == target.id))).all()
        moved = await client.patch(_user(target.id), headers=headers(caller), data=form)
        assert moved.status_code == 200, moved.text
        assert await tree_assignments(db, target.id) == [(administrator.id, "root")]
        assert (await db.exec(select(SystemRoleAssignment.id)
                              .where(col(SystemRoleAssignment.user_id) == target.id))).all() == system_before
        assert await is_administrator(db, target.id)
    assert await _audit(db, AuditEvent.ROLE_ASSIGNMENT_DELETE) == []


async def test_a_type_change_with_a_home_move_gives_the_new_base_role_at_the_new_home_once(client, db, headers):
    corps, brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    analyst = await builtin_role(db, BuiltinRole.ANALYST)
    changed = await client.patch(_user(target.id), headers=headers(caller),
                                 data={"user_type": "analyst", "home_group_id": str(brigade.id)})
    assert changed.status_code == 200, changed.text
    assert (changed.json()["user_type"], changed.json()["home_group_id"]) == ("analyst", brigade.id)
    assert await tree_assignments(db, target.id) == [(analyst.id, f"g:{brigade.id}")]
    # the new base role already held at the new home: still once
    other = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    await assign(db, other, analyst, Node.post(p2.id))
    changed = await client.patch(_user(other.id), headers=headers(caller),
                                 data={"user_type": "analyst", "post_id": str(p2.id)})
    assert changed.status_code == 200, changed.text
    assert await tree_assignments(db, other.id) == [(analyst.id, f"p:{p2.id}")]


async def test_a_type_change_to_system_administrator_with_a_home_move_ends_at_the_root(client, db, headers):
    _corps, _brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    caller = await make_admin(db)
    target = await make_typed_user(db, UserType.ADMINISTRATOR, post_id=p1.id)
    administrator = await builtin_role(db, BuiltinRole.ADMINISTRATOR)
    changed = await client.patch(_user(target.id), headers=headers(caller),
                                 data={"user_type": "system_administrator", "post_id": str(p2.id)})
    assert changed.status_code == 200, changed.text
    assert await tree_assignments(db, target.id) == [(administrator.id, "root")]


async def test_the_caller_must_be_able_to_grant_the_base_role_at_the_new_home(client, db, headers):
    """Moving the base role is granting it at the new node: user.update covering both homes is not enough"""
    _corps, _brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, caller, [P.USER_VIEW, P.USER_UPDATE, *sorted(OPERATOR)], Node.post(p1.id))
    await give(db, caller, [P.USER_VIEW, P.USER_UPDATE, P.POST_VIEW], Node.post(p2.id))
    refused = await client.patch(_user(target.id), headers=headers(caller),
                                 data={"post_id": str(p2.id), "username_alias": "Moved"})
    assert refused.status_code == 403, refused.text
    body = refused.json()
    assert body["code"] == "grant_exceeds_own_permissions"
    assert body["missing"] == sorted(OPERATOR - {P.POST_VIEW.value})
    # nothing of the request was written
    await db.refresh(target)
    assert (target.post_id, target.username_alias) == (p1.id, f"User {target.username.split('_')[1]}")
    assert await tree_assignments(db, target.id) == [(operator.id, f"p:{p1.id}")]
    assert await _audit(db, AuditEvent.USER_UPDATE) == []
    # with the permissions of the base role at the new home the same request passes
    await give(db, caller, sorted(OPERATOR), Node.post(p2.id))
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"post_id": str(p2.id)})
    assert moved.status_code == 200, moved.text
    assert await tree_assignments(db, target.id) == [(operator.id, f"p:{p2.id}")]


async def test_a_user_moving_their_own_home_takes_their_base_role_along(client, db, headers):
    """check_target_user asks nothing about the caller's own assignments: the rule of the assignment API still does"""
    _corps, brigade, _plain, (p1, *_) = await make_unit_tree(db)
    caller = await make_typed_user(db, UserType.ADMINISTRATOR, home_group_id=brigade.id)
    administrator = await builtin_role(db, BuiltinRole.ADMINISTRATOR)
    moved = await client.patch(_user(caller.id), headers=headers(caller), data={"post_id": str(p1.id)})
    assert moved.status_code == 200, moved.text
    assert await tree_assignments(db, caller.id) == [(administrator.id, f"p:{p1.id}")]
    # now the administrator of the post only: the brigade is out of reach
    back = await client.patch(_user(caller.id), headers=headers(caller), data={"home_group_id": str(brigade.id)})
    assert back.status_code == 403 and back.json()["action"] == "move_user", back.text


async def test_the_move_is_audited_at_both_nodes_and_published(client, db, headers, events_on):
    corps, brigade, _plain, (p1, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    (old_id,) = (await db.exec(select(RoleAssignment.id).where(col(RoleAssignment.user_id) == target.id))).all()
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"home_group_id": str(brigade.id)})
    assert moved.status_code == 200, moved.text
    (new_row,) = (await db.exec(select(RoleAssignment).where(col(RoleAssignment.user_id) == target.id))).all()
    assert new_row.id != old_id and new_row.created_by == caller.id

    (removed,) = await _audit(db, AuditEvent.ROLE_ASSIGNMENT_DELETE)
    assert (removed.user_id, removed.resource_id, removed.scope_key) == (caller.id, old_id, f"p:{p1.id}")
    assert removed.params == {"username": target.username, "role_name": operator.name, "node_name": p1.name}
    assert removed.old_values["id"] == old_id and removed.old_values["scope_key"] == f"p:{p1.id}"
    (created,) = await _audit(db, AuditEvent.ROLE_ASSIGNMENT_CREATE)
    assert (created.user_id, created.resource_id, created.scope_key) == (caller.id, new_row.id, f"g:{brigade.id}")
    assert created.params == {"username": target.username, "role_name": operator.name, "node_name": brigade.name}
    assert created.new_values["scope_key"] == f"g:{brigade.id}" and created.new_values["role_id"] == operator.id
    (update,) = await _audit(db, AuditEvent.USER_UPDATE)
    (entry,) = update.new_values["moved_assignments"]
    assert entry["before"]["id"] == old_id and entry["after"]["id"] == new_row.id and "merged_into" not in entry

    # user.changed at the new home and at the old one, nothing else: the hub reloads the grants of the subject
    events = [(row.type, row.scope_key, row.user_id) for row in (await db.exec(
        select(OutboxEvent).order_by(col(OutboxEvent.id)))).all()]
    assert events == [("user.changed", f"cg:{brigade.id}", target.id), ("user.changed", f"p:{p1.id}", None)]


async def test_a_moved_user_acts_at_the_new_home_and_no_longer_at_the_old(client, db, headers):
    corps, _brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"post_id": str(p2.id)})
    assert moved.status_code == 200, moved.text
    # the rights of the request: the operator reads the new post, the old one no longer
    assert (await client.get(V1.path(PostRoutes.POST_BY_ID, post_id=p2.id), headers=headers(target))).status_code == 200
    assert (await client.get(V1.path(PostRoutes.POST_BY_ID, post_id=p1.id), headers=headers(target))).status_code == 403


async def test_with_a_type_change_the_new_base_role_is_the_one_granted_at_the_new_home(client, db, headers):
    """One request answers as the two would (the type, then the home): operator -> viewer with a move needs the
    viewer role grantable at the new home, not the operator role"""
    _corps, _brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    viewer = await builtin_role(db, BuiltinRole.VIEWER)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, caller, [P.USER_VIEW, P.USER_UPDATE, *sorted(OPERATOR)], Node.post(p1.id))
    await give(db, caller, [P.USER_VIEW, P.USER_UPDATE, *sorted(VIEW)], Node.post(p2.id))
    # the move alone is refused: the operator role is not grantable at the new home
    alone = await client.patch(_user(target.id), headers=headers(caller), data={"post_id": str(p2.id)})
    assert alone.status_code == 403 and alone.json()["code"] == "grant_exceeds_own_permissions", alone.text
    both = await client.patch(_user(target.id), headers=headers(caller),
                              data={"user_type": "viewer", "post_id": str(p2.id)})
    assert both.status_code == 200, both.text
    assert (both.json()["user_type"], both.json()["post_id"]) == ("viewer", p2.id)
    assert await tree_assignments(db, target.id) == [(viewer.id, f"p:{p2.id}")]
    # the audit rows of the move name the role that moved: the new type's
    (removed,) = await _audit(db, AuditEvent.ROLE_ASSIGNMENT_DELETE)
    (created,) = await _audit(db, AuditEvent.ROLE_ASSIGNMENT_CREATE)
    assert (removed.params["role_name"], removed.scope_key) == (viewer.name, f"p:{p1.id}")
    assert (created.params["role_name"], created.scope_key) == (viewer.name, f"p:{p2.id}")
    (update,) = await _audit(db, AuditEvent.USER_UPDATE)
    assert len(update.new_values["replaced_assignments"]) == 1 and len(update.new_values["moved_assignments"]) == 1


async def test_a_type_change_with_a_move_is_refused_without_the_new_base_role_at_the_new_home(client, db, headers):
    _corps, _brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, caller, [P.USER_VIEW, P.USER_UPDATE, *sorted(SENIOR_OPERATOR)], Node.post(p1.id))
    await give(db, caller, [P.USER_VIEW, P.USER_UPDATE, *sorted(OPERATOR)], Node.post(p2.id))
    refused = await client.patch(_user(target.id), headers=headers(caller),
                                 data={"user_type": "senior_operator", "post_id": str(p2.id)})
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "grant_exceeds_own_permissions"
    assert refused.json()["missing"] == sorted(SENIOR_OPERATOR - OPERATOR)
    # nothing written: the type, the home, the assignment, no audit row
    await db.refresh(target)
    assert (target.user_type, target.post_id) == ("operator", p1.id)
    assert await tree_assignments(db, target.id) == [(operator.id, f"p:{p1.id}")]
    assert await _audit(db, AuditEvent.USER_UPDATE) == []
    # each half alone is what two requests would answer: the type change passes, the move after it does not
    typed = await client.patch(_user(target.id), headers=headers(caller), data={"user_type": "senior_operator"})
    assert typed.status_code == 200, typed.text
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"post_id": str(p2.id)})
    assert moved.status_code == 403 and moved.json()["missing"] == sorted(SENIOR_OPERATOR - OPERATOR), moved.text


async def test_a_change_away_from_system_administrator_keeps_administrator_at_the_root(client, db, headers):
    """The type change keeps the node of the base role (the root); the move takes along only what is at the old
    home: a user who had a home keeps administrator at the root, a user without one takes it to the first home"""
    _corps, brigade, _plain, (p1, p2, *_) = await make_unit_tree(db)
    caller = await make_admin(db)
    administrator = await builtin_role(db, BuiltinRole.ADMINISTRATOR)
    homed = await make_admin(db, post_id=p1.id)
    changed = await client.patch(_user(homed.id), headers=headers(caller),
                                 data={"user_type": "administrator", "post_id": str(p2.id)})
    assert changed.status_code == 200, changed.text
    assert await tree_assignments(db, homed.id) == [(administrator.id, "root")]
    homeless = await make_admin(db)
    changed = await client.patch(_user(homeless.id), headers=headers(caller),
                                 data={"user_type": "administrator", "home_group_id": str(brigade.id)})
    assert changed.status_code == 200, changed.text
    assert await tree_assignments(db, homeless.id) == [(administrator.id, f"g:{brigade.id}")]
    assert await is_administrator(db, caller.id)


async def test_the_grant_at_the_new_home_answers_before_the_state_of_the_node(client, db, headers):
    """Scope before existence: a caller whose user.update covers the new node but who cannot grant the base role
    there gets the same 403 for an unknown, an archived and a live post or group"""
    _corps, brigade, plain, (p1, p2, *_) = await make_unit_tree(db)
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await give(db, caller, [P.USER_VIEW, P.USER_UPDATE])                    # at the root: every node is in reach
    await give(db, caller, sorted(OPERATOR), Node.post(p1.id))
    p2.is_deleted = True
    plain.is_deleted = True
    db.add(p2)
    db.add(plain)
    await db.commit()
    for form in ({"post_id": str(10**6)}, {"post_id": str(p2.id)}, {"home_group_id": str(10**6)},
                 {"home_group_id": str(plain.id)}, {"home_group_id": str(brigade.id)}):
        refused = await client.patch(_user(target.id), headers=headers(caller), data=form)
        assert refused.status_code == 403, (form, refused.text)
        assert refused.json()["code"] == "grant_exceeds_own_permissions", form
        assert refused.json()["missing"] == sorted(OPERATOR), form
    # a caller able to grant there is told of the node
    admin = await make_admin(db)
    for form, status, code in (({"post_id": str(10**6)}, 404, "post_not_found"),
                               ({"post_id": str(p2.id)}, 409, "post_archived"),
                               ({"home_group_id": str(10**6)}, 404, "scope_group_not_found"),
                               ({"home_group_id": str(plain.id)}, 409, "scope_group_archived")):
        answer = await client.patch(_user(target.id), headers=headers(admin), data=form)
        assert (answer.status_code, answer.json()["code"]) == (status, code), (form, answer.text)
    assert await tree_assignments(db, target.id) == [((await builtin_role(db, BuiltinRole.OPERATOR)).id, f"p:{p1.id}")]


async def test_a_deactivated_user_takes_the_base_role_along(client, db, headers):
    corps, brigade, _plain, (p1, *_) = await make_unit_tree(db)
    caller = await make_node_administrator(db, Node.group(corps.id))
    target = await make_typed_user(db, UserType.OPERATOR, post_id=p1.id)
    operator = await builtin_role(db, BuiltinRole.OPERATOR)
    target.is_active = False
    db.add(target)
    await db.commit()
    moved = await client.patch(_user(target.id), headers=headers(caller), data={"home_group_id": str(brigade.id)})
    assert moved.status_code == 200, moved.text
    assert (moved.json()["is_active"], moved.json()["home_group_id"]) == (False, brigade.id)
    assert await tree_assignments(db, target.id) == [(operator.id, f"g:{brigade.id}")]
