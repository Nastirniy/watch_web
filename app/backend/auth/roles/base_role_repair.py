"""Moving the base role to the home of the users the report lists (owner 2026-12-18, option b):
`python -m app.backend.cli.base_roles` (dry run) and `--apply`.

The report is auth/roles/integrity.base_roles_away_from_home: users whose type's tree base role (not at_root) is not held
at their home node. A home move takes the base role along only since 2026-12-10, so users moved before that kept it at an
earlier home, or hold it nowhere. Per user, one transaction:

- the locks of a home move (auth/roles/locks.lock_user_and_roles: the administrators' lock, the home node, the user, its
  assignments and roles), then the user is read again and everything is decided on the locked rows: the home changed, the
  type changed to one whose base role is at the root, or the role is at home now: skipped with a note;
- the type's built-in tree base role is given at the home node first (a user keeps at least one assignment);
- held at exactly one other node (the earlier home): removed there; held at two or more other nodes: they stay and the
  note names them; held nowhere: only given.

Audit and events as the home move writes them for its base role: role_assignment.create at the new node and
role_assignment.delete at the old one (each with its node as scope), then one user.changed. No one acts: user_id is
null and every row carries via base_roles (the places match-posts precedent). Archived and deactivated users are
fixed like the others. A run is safe while the API runs; a second run finds nothing left.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import AsyncIterator, Dict, Optional, Tuple

from loguru import logger
from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.roles.integrity import BaseRoleAway, base_roles_away_from_home
from app.backend.auth.roles.locks import lock_user_and_roles
from app.backend.auth.roles.user_types import USER_TYPES
from app.backend.auth.tree.scope import Node, home_node
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import UserType
from app.backend.models.role import Role
from app.backend.models.role_assignment import RoleAssignment, scope_columns
from app.backend.services.audit import create_audit_log, home_scope, node_name, role_name
from app.backend.services.events import publish_user_changed

VIA = "base_roles"


class RepairStatus(str, Enum):
    PLANNED = "planned"             # a dry run: what --apply would do
    FIXED = "fixed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class RepairOutcome:
    away: BaseRoleAway              # the user as the report listed them
    status: RepairStatus
    text: str                       # the action (planned or done) or the reason of a skip
    note: str = ""                  # something the owner should look at (the role stays at several other nodes)


def planned_action(away: BaseRoleAway) -> Tuple[str, str]:
    """(the action, the note) for the user as the report listed them"""
    if not away.held_at:
        return f"give {away.role} at {away.home}", ""
    if len(away.held_at) == 1:
        return f"give {away.role} at {away.home}, remove it at {away.held_at[0]}", ""
    where = ", ".join(away.held_at)
    return (f"give {away.role} at {away.home}, keep it at {where}",
            f"{away.role} is held at {len(away.held_at)} other nodes ({where}): none of them removed")


async def base_role_ids(session: AsyncSession, away: Tuple[BaseRoleAway, ...]) -> Dict[str, int]:
    """built-in key -> role id for the roles the listed users should hold (plain columns, before any lock)"""
    keys = sorted({item.role for item in away})
    if not keys:
        return {}
    rows = (await session.exec(select(Role.builtin_key, Role.id).where(col(Role.builtin_key).in_(keys)))).all()
    return {key: role_id for key, role_id in rows if key is not None}


async def repair_user(session_maker: async_sessionmaker[AsyncSession], away: BaseRoleAway, role_id: int) -> RepairOutcome:
    """One user, one transaction (committed here): see the module"""
    home = Node.parse(away.home)
    async with session_maker() as session:
        user = await lock_user_and_roles(session, away.user_id,
                                         post_id=home.id if home.kind == "post" else None,
                                         home_group_id=home.id if home.kind == "group" else None,
                                         also_roles=(role_id,))
        # Decided on the locked rows, not on the report
        current_home = home_node(user.post_id, user.home_group_id)
        spec = USER_TYPES[UserType(user.user_type)].tree_base
        if current_home != home:
            await session.rollback()
            return RepairOutcome(away, RepairStatus.SKIPPED,
                                 f"the home is now {current_home.key}, not {home.key}")
        if spec.at_root or spec.role.value != away.role:
            await session.rollback()
            return RepairOutcome(away, RepairStatus.SKIPPED, "the type of the user changed")
        held = {key: row_id for key, row_id in (await session.exec(
            select(RoleAssignment.scope_key, RoleAssignment.id)
            .where(col(RoleAssignment.user_id) == user.id, col(RoleAssignment.role_id) == role_id)
        )).all()}
        if home.key in held:
            await session.rollback()
            return RepairOutcome(away, RepairStatus.SKIPPED, f"{away.role} is held at {home.key} now")
        others = sorted(held)
        removed: Optional[dict] = None
        added = RoleAssignment(user_id=user.id, role_id=role_id, created_by=None, **scope_columns(home))
        session.add(added)
        await session.flush()
        old_node: Optional[Node] = None
        if len(others) == 1:
            old_node = Node.parse(others[0])
            row = (await session.exec(select(RoleAssignment).where(col(RoleAssignment.id) == held[others[0]]))).one()
            removed = row.model_dump()
            session.expunge(row)
            # A core statement, like the assignment API: no ORM cascade in the async session
            await session.exec(sa_delete(RoleAssignment).where(col(RoleAssignment.id) == removed["id"]))
        added_values = added.model_dump()
        role = await role_name(session, role_id)
        await create_audit_log(
            session, AuditEvent.ROLE_ASSIGNMENT_CREATE,
            params={"username": user.username, "role_name": role, "node_name": await node_name(session, home),
                    "via": VIA},
            scope=home, resource_id=added.id, new_values=added_values)
        if removed is not None and old_node is not None:
            await create_audit_log(
                session, AuditEvent.ROLE_ASSIGNMENT_DELETE,
                params={"username": user.username, "role_name": role, "node_name": await node_name(session, old_node),
                        "via": VIA},
                scope=old_node, resource_id=removed["id"], old_values=removed)
        user.updated_at = datetime.now(timezone.utc)
        session.add(user)
        publish_user_changed(session, user.id, home_scope(user))
        text, note = planned_action(replace(away, held_at=tuple(others)))
        await session.commit()
        logger.info(f"base_roles: user {user.id} {text}")
        return RepairOutcome(away, RepairStatus.FIXED, text, note)


async def repair_base_roles(session_maker: async_sessionmaker[AsyncSession], apply: bool) -> AsyncIterator[RepairOutcome]:
    """One outcome per listed user, by id, as it is decided: planned (a dry run, nothing written, no lock) or fixed /
    skipped (apply). Each fixed user is committed before the next one starts, so an error ends the run with the users
    done so far written; the next run continues."""
    async with session_maker() as session:
        away = await base_roles_away_from_home(session)
        role_ids = await base_role_ids(session, away)
        await session.rollback()
    for item in away:
        if not apply:
            text, note = planned_action(item)
            yield RepairOutcome(item, RepairStatus.PLANNED, text, note)
        else:
            yield await repair_user(session_maker, item, role_ids[item.role])
