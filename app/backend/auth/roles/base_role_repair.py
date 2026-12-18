"""Moving the base role to the home of the users the report lists (owner 2026-12-18, option b):
`python -m app.backend.cli.base_roles` (dry run) and `--apply`.

The report is auth/roles/integrity.base_roles_away_from_home: users whose type's tree base role (not at_root) is not held
at their home node. A home move takes the base role along only since 2026-12-10, so users moved before that kept it at an
earlier home, or hold it nowhere. Per user, one transaction:

- the locks of a home move (auth/roles/locks.lock_user_and_roles: the administrators' lock, the home node, the user, its
  assignments and roles), then the user is read again and everything is decided on the locked rows: the home changed, the
  type changed to one whose base role is at the root, or the role is at home now: skipped with a note;
- a user without a home (the root) is skipped unless include_root: the role would act on every post;
  an archived home node is skipped too (the assignment API refuses it); a user gone since the report is skipped;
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
from app.backend.auth.tree.scope import ROOT, Node, home_node
from app.backend.enums.audit import AuditEvent
from app.backend.enums.errors import ErrorCode
from app.backend.enums.general import UserType
from app.backend.errors.problems import ApiError
from app.backend.models.post import Post
from app.backend.models.role import Role
from app.backend.models.role_assignment import RoleAssignment, scope_columns
from app.backend.models.scope_group import ScopeGroup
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
    listed_held_at: Optional[Tuple[str, ...]] = None    # the nodes of the report, when the locked read found others


ROOT_SKIP = "home is the root: needs --include-root"


def planned_action(away: BaseRoleAway) -> Tuple[str, str]:
    """(the action, the note) for the user as the report listed them"""
    home = "the root (every post)" if away.home == ROOT.key else away.home
    if not away.held_at:
        return f"give {away.role} at {home}", ""
    if len(away.held_at) == 1:
        return f"give {away.role} at {home}, remove it at {away.held_at[0]}", ""
    where = ", ".join(away.held_at)
    return (f"give {away.role} at {home}, keep it at {where}",
            f"{away.role} is held at {len(away.held_at)} other nodes ({where}): none of them removed")


async def base_role_ids(session: AsyncSession, away: Tuple[BaseRoleAway, ...]) -> Dict[str, int]:
    """built-in key -> role id for the roles the listed users should hold (plain columns, before any lock)"""
    keys = sorted({item.role for item in away})
    if not keys:
        return {}
    rows = (await session.exec(select(Role.builtin_key, Role.id).where(col(Role.builtin_key).in_(keys)))).all()
    return {key: role_id for key, role_id in rows if key is not None}


async def repair_user(session_maker: async_sessionmaker[AsyncSession], away: BaseRoleAway, role_id: int,
                      include_root: bool = False) -> RepairOutcome:
    """One user, one transaction (committed here): see the module"""
    home = Node.parse(away.home)
    if home == ROOT and not include_root:
        # No home: the base role would act on every post, and nobody asked for it
        return RepairOutcome(away, RepairStatus.SKIPPED, ROOT_SKIP, ROOT_SKIP)
    async with session_maker() as session:
        try:
            user = await lock_user_and_roles(session, away.user_id,
                                             post_id=home.id if home.kind == "post" else None,
                                             home_group_id=home.id if home.kind == "group" else None,
                                             also_roles=(role_id,))
        except ApiError as exc:
            if exc.code is not ErrorCode.USER_NOT_FOUND:
                raise
            await session.rollback()
            return RepairOutcome(away, RepairStatus.SKIPPED, "user no longer exists")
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
        if home.kind != "root":
            # The node row is held shared since lock_user_and_roles: what is read here stays until the commit. The
            # assignment API refuses an archived node as well
            archived = (await session.exec(
                select(Post.is_deleted).where(col(Post.id) == home.entity_id) if home.kind == "post"
                else select(ScopeGroup.is_deleted).where(col(ScopeGroup.id) == home.entity_id))).first()
            if archived is None or archived:
                await session.rollback()
                return RepairOutcome(away, RepairStatus.SKIPPED,
                                     "home is archived" if archived else "the home node no longer exists")
        held = {key: row_id for key, row_id in (await session.exec(
            select(RoleAssignment.scope_key, RoleAssignment.id)
            .where(col(RoleAssignment.user_id) == user.id, col(RoleAssignment.role_id) == role_id)
        )).all()}
        others = sorted(held)
        listed = away.held_at if tuple(others) != away.held_at else None
        if home.key in held:
            await session.rollback()
            return RepairOutcome(replace(away, held_at=tuple(others)), RepairStatus.SKIPPED,
                                 f"{away.role} is held at {home.key} now", listed_held_at=listed)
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
        if removed is not None and old_node is not None:
            await create_audit_log(
                session, AuditEvent.ROLE_ASSIGNMENT_DELETE,
                params={"username": user.username, "role_name": role, "node_name": await node_name(session, old_node),
                        "via": VIA},
                scope=old_node, resource_id=removed["id"], old_values=removed)
        await create_audit_log(
            session, AuditEvent.ROLE_ASSIGNMENT_CREATE,
            params={"username": user.username, "role_name": role, "node_name": await node_name(session, home),
                    "via": VIA},
            scope=home, resource_id=added.id, new_values=added_values)
        user.updated_at = datetime.now(timezone.utc)
        session.add(user)
        publish_user_changed(session, user.id, home_scope(user))
        text, note = planned_action(replace(away, held_at=tuple(others)))
        await session.commit()
        logger.info(f"base_roles: user {user.id} {text}")
        return RepairOutcome(replace(away, held_at=tuple(others)), RepairStatus.FIXED, text, note, listed)


async def repair_base_roles(session_maker: async_sessionmaker[AsyncSession], apply: bool,
                            include_root: bool = False) -> AsyncIterator[RepairOutcome]:
    """One outcome per listed user, by id, as it is decided: planned (a dry run, nothing written, no lock) or fixed /
    skipped (apply). Each fixed user is committed before the next one starts, so an error ends the run with the users
    done so far written; the next run continues."""
    async with session_maker() as session:
        away = await base_roles_away_from_home(session)
        role_ids = await base_role_ids(session, away)
        await session.rollback()
    for item in away:
        if not apply and Node.parse(item.home) == ROOT and not include_root:
            yield RepairOutcome(item, RepairStatus.SKIPPED, ROOT_SKIP, ROOT_SKIP)
        elif not apply:
            text, note = planned_action(item)
            yield RepairOutcome(item, RepairStatus.PLANNED, text, note)
        else:
            yield await repair_user(session_maker, item, role_ids[item.role], include_root)
