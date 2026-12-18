"""Reading the audit log: the rows a caller may see (AuditVisibility), filtered by AuditCriteria, newest first.

A page costs three queries whatever its size: the rows, the actors' usernames (as they are now), the names of the
scope nodes (as they are now). The service returns AuditEntry dataclasses; each API version builds its response
(one model per event) from them. No FastAPI.
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import false, literal, or_, true
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import Node, NodeKind, ScopeTree
from app.backend.config import settings
from app.backend.enums.audit import AuditCategory, AuditEvent
from app.backend.enums.general import Permissions, ScopeGroupKind, SortOrder
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine, stored_value
from app.backend.models.audit import AuditLog
from app.backend.models.post import Post
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.user import User
from app.backend.services.scope.units import is_unit
from app.backend.utils.columns import QueryT, union_rows

ROOT_KEY = Node.root().key
CATALOG_CODES = tuple(event.code for event in AuditEvent)
_DESCENDING = (SortOrder.DESCENDING, SortOrder.DESCENDING_NULLS_FIRST, SortOrder.DESCENDING_NULLS_LAST)


# ------------------------------------------------------------------ who sees what

@dataclass(frozen=True)
class AuditVisibility:
    """The rows a caller may read. everything: every row (audit.view). Otherwise rows whose scope post is in posts or
    whose scope group is in groups (None: every post / every group, and the root: a grant at the root); a row without
    a scope never. device_fields: ip_address, user_agent, session_id and request_url are shown (audit.view only).
    named_posts / named_groups: the posts and groups the reader may be told of as the workspace of a row (None: every
    one; the default names none, so a visibility built without them leaks no name). The workspace of a row is where
    the client was working, independent of where the event happened, so it may be a node the reader cannot see:
    then the entry carries no workspace (named_workspaces)."""
    everything: bool
    posts: Optional[FrozenSet[int]]
    groups: Optional[FrozenSet[int]]
    device_fields: bool
    named_posts: Optional[FrozenSet[int]] = frozenset()
    named_groups: Optional[FrozenSet[int]] = frozenset()


EVERYTHING = AuditVisibility(everything=True, posts=None, groups=None, device_fields=True,
                             named_posts=None, named_groups=None)
NOTHING = AuditVisibility(everything=False, posts=frozenset(), groups=frozenset(), device_fields=False)


def named_workspaces(auth: AuthContext, rights: Sequence[Permissions] = (Permissions.AUDIT_VIEW_SCOPE,),
                     ) -> Tuple[Optional[FrozenSet[int]], Optional[FrozenSet[int]]]:
    """(posts, groups) a scoped reader may be told of as the workspace of a row: the rule of the scope filters of the
    list (narrow_scope_filters), so a filter never locates a workspace the entry would hide: a post where every one
    of the rights is in effect, a group node_named with every one of them. rights: audit.view_scope for the list, and
    for the export (the same rights its rows and its filters use) audit.view_scope with export.create. None is every
    one (audit.view)."""
    if auth.has_anywhere(Permissions.AUDIT_VIEW):
        return None, None
    posts: Optional[FrozenSet[int]] = None
    groups: Optional[FrozenSet[int]] = frozenset(auth.tree.group_parent)
    for right in rights:
        posts_of = auth.posts_with(right)
        if posts_of is not None:
            posts = posts_of if posts is None else posts & posts_of
        # AccessControlService.node_named for a group (not imported: the web framework stays out of services), kept
        # equal by tests/audit/test_audit_workspace.py: on one path with a node holding the right, or inside the
        # subtree where scope_group.view is held
        named = frozenset(group_id for group_id in auth.tree.group_parent
                          if auth.on_path(right, Node.group(group_id))
                          or auth.covers(Permissions.SCOPE_GROUP_VIEW, Node.group(group_id)))
        groups = named if groups is None else groups & named
    return posts, groups


def visibility_of(auth: AuthContext) -> AuditVisibility:
    """What the caller may read of the audit log. audit.view (system, held at the root through a system role): every
    row and every column. Otherwise audit.view_scope (tree): the rows of the posts where it is in effect (posts_with:
    a group grant reaches the archived posts below it, a grant on an archived post applies nowhere), the rows of the
    groups inside a subtree where it is held (groups_with) and, held at the root, the rows at the root; never a row
    without a scope, never the device fields. Without either permission nothing (the route's require() answers 403
    before)."""
    if auth.has_anywhere(Permissions.AUDIT_VIEW):
        return EVERYTHING
    if auth.has_anywhere(Permissions.AUDIT_VIEW_SCOPE):
        named_posts, named_groups = named_workspaces(auth)
        return AuditVisibility(everything=False, posts=auth.posts_with(Permissions.AUDIT_VIEW_SCOPE),
                               groups=auth.groups_with(Permissions.AUDIT_VIEW_SCOPE), device_fields=False,
                               named_posts=named_posts, named_groups=named_groups)
    return NOTHING


def visible_clause(visibility: AuditVisibility) -> ColumnElement[bool]:
    if visibility.everything:
        return true()
    parts: List[ColumnElement[bool]] = []
    if visibility.posts is None:
        parts.append(col(AuditLog.scope_post_id).is_not(None))
        parts.append(col(AuditLog.scope_key) == ROOT_KEY)
    elif visibility.posts:
        parts.append(col(AuditLog.scope_post_id).in_(sorted(visibility.posts)))
    if visibility.groups is None:
        parts.append(col(AuditLog.scope_group_id).is_not(None))
    elif visibility.groups:
        parts.append(col(AuditLog.scope_group_id).in_(sorted(visibility.groups)))
    return or_(*parts) if parts else false()


# ------------------------------------------------------------------ criteria

@dataclass(frozen=True, kw_only=True)
class AuditCriteria(ListCriteria):
    """What the audit log is filtered by; each API version converts its query model into it (the same names).

    events / categories: any of these stored values (legacy.unknown also matches rows without an event or with a code
    the catalog does not have). user_ids, resource_types, resource_ids: any of these values. post_ids: rows at any of
    these posts. group_ids, corps_ids, brigade_ids: rows at any of the nodes or below them in the scope tree as it is
    now (in corps_ids / brigade_ids a group of another kind matches nothing). Several fields given: all must hold.
    The route narrows the scope fields of every reader first (narrow_scope_filters). session_id needs the device
    fields (without them it matches nothing). before_id: rows with a smaller id (the keyset of the default order, id
    descending). workspace_post_ids / workspace_group_ids: rows whose workspace (X-Workspace) is exactly one of these
    posts / groups; the route narrows them like post_ids / group_ids."""
    sort_order: SortOrder = SortOrder.DESCENDING
    events: Optional[List[str]] = None
    categories: Optional[List[AuditCategory]] = None
    user_ids: Optional[List[int]] = None
    resource_types: Optional[List[str]] = None
    resource_ids: Optional[List[int]] = None
    success: Optional[bool] = None
    created_from: Optional[datetime] = None
    created_to: Optional[datetime] = None
    request_id: Optional[str] = None
    session_id: Optional[str] = None
    post_ids: Optional[List[int]] = None
    group_ids: Optional[List[int]] = None
    corps_ids: Optional[List[int]] = None
    brigade_ids: Optional[List[int]] = None
    workspace_post_ids: Optional[List[int]] = None
    workspace_group_ids: Optional[List[int]] = None
    before_id: Optional[int] = None


def _at_or_below(tree: ScopeTree, group_ids: Iterable[int]) -> ColumnElement[bool]:
    """Rows at any of the groups (known to the tree or not) or anywhere below one of them. An id the tree does not
    know matches only rows at that id (no Node is built for it: 0 and negative ids name no node)."""
    groups: set[int] = set()
    posts: set[int] = set()
    for group_id in group_ids:
        groups.add(group_id)
        if group_id in tree.group_parent:
            node = Node.group(group_id)
            groups |= tree.groups_under(node)
            posts |= tree.posts_under(node)
    return or_(col(AuditLog.scope_group_id).in_(sorted(groups)), col(AuditLog.scope_post_id).in_(sorted(posts)))


class AuditFilterService(SimpleFilterEngine[AuditCriteria]):
    """The filters of the audit log list"""

    MODEL = AuditLog
    CRITERIA = AuditCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id"]

    @classmethod
    def conditions(cls, query: QueryT, params: AuditCriteria, visibility: AuditVisibility,
                   tree: ScopeTree) -> QueryT:
        """The rows the caller may see that match the criteria: every WHERE of the list, no order and no page (the
        list adds them in apply_filters; the export reads the same rows in chunks, services/audit/export.py)"""
        params = cls.criteria(params)
        query = query.where(visible_clause(visibility))
        if params.events:
            codes = [stored_value(code) for code in params.events]
            matches: ColumnElement[bool] = col(AuditLog.event).in_(codes)
            if AuditEvent.LEGACY_UNKNOWN.code in codes:
                matches = or_(matches, col(AuditLog.event).is_(None), col(AuditLog.event).not_in(CATALOG_CODES))
            query = query.where(matches)
        query = cls._apply_in_list(query, col(AuditLog.category), params.categories)
        query = cls._apply_in_list(query, col(AuditLog.user_id), params.user_ids)
        query = cls._apply_in_list(query, col(AuditLog.resource_type), params.resource_types)
        query = cls._apply_in_list(query, col(AuditLog.resource_id), params.resource_ids)
        query = cls._apply_exact(query, col(AuditLog.success), params.success)
        query = cls._apply_range(query, col(AuditLog.created_at), params.created_from, params.created_to)
        query = cls._apply_exact(query, col(AuditLog.request_id), params.request_id)
        if params.session_id is not None:
            query = query.where(col(AuditLog.session_id) == params.session_id if visibility.device_fields else false())
        query = cls._apply_in_list(query, col(AuditLog.scope_post_id), params.post_ids)
        if params.group_ids:
            query = query.where(_at_or_below(tree, params.group_ids))
        for kind, unit_ids in ((ScopeGroupKind.CORPS, params.corps_ids), (ScopeGroupKind.BRIGADE, params.brigade_ids)):
            if unit_ids:
                units = [unit_id for unit_id in unit_ids if is_unit(tree, kind, unit_id)]
                query = query.where(_at_or_below(tree, units) if units else false())
        for prefix, workspace_ids in (("p", params.workspace_post_ids), ("g", params.workspace_group_ids)):
            if workspace_ids:
                query = query.where(col(AuditLog.workspace_key).in_([f"{prefix}:{node_id}" for node_id in workspace_ids]))
        if params.before_id is not None:
            query = query.where(col(AuditLog.id) < params.before_id)
        return query

    @classmethod
    def newest_first(cls, params: AuditCriteria) -> bool:
        return params.sort_order in _DESCENDING

    @classmethod
    def apply_filters(cls, query: QueryT, params: AuditCriteria, visibility: AuditVisibility,
                      tree: ScopeTree) -> QueryT:
        params = cls.criteria(params)
        query = cls.conditions(query, params, visibility, tree)
        order = col(AuditLog.id).desc() if cls.newest_first(params) else col(AuditLog.id).asc()
        return cls._apply_pagination(query.order_by(order), params)


# ------------------------------------------------------------------ entries

@dataclass(frozen=True)
class AuditActor:
    id: int
    username: Optional[str]     # as it is now; None for an id no user has


@dataclass(frozen=True)
class AuditScope:
    kind: NodeKind
    id: Optional[int]
    name: Optional[str]         # as it is now; the application name at the root; None for a node that is gone


@dataclass(frozen=True)
class AuditEntry:
    """One audit row as a reader sees it. event / category as stored (None on old rows); message: the English
    sentence old rows kept in details (None on new rows); details: the stored details object (None when the row has
    none: new rows never write it). The device fields are None without visibility of them."""
    id: int
    created_at: datetime
    event: Optional[str]
    category: Optional[str]
    action: str
    resource_type: str
    resource_id: Optional[int]
    params: Optional[Dict[str, Any]]
    message: Optional[str]
    details: Optional[Dict[str, Any]]
    actor: Optional[AuditActor]
    scope: Optional[AuditScope]
    workspace: Optional[AuditScope]     # where the client worked; None without the header or for a node the reader may not name
    success: bool
    old_values: Optional[Dict[str, Any]]
    new_values: Optional[Dict[str, Any]]
    request_id: Optional[str]
    ip_address: Optional[str] = field(default=None)
    user_agent: Optional[str] = field(default=None)
    session_id: Optional[str] = field(default=None)
    request_url: Optional[str] = field(default=None)


def _node(row: AuditLog) -> Optional[Node]:
    if row.scope_post_id is not None:
        return Node.post(row.scope_post_id)
    if row.scope_group_id is not None:
        return Node.group(row.scope_group_id)
    if row.scope_key is not None:
        try:
            return Node.parse(row.scope_key)
        except ValueError:
            return None
    return None


def _named_workspace(row: AuditLog, visibility: AuditVisibility) -> Optional[Node]:
    """The workspace of the row when the reader may be told of it (AuditVisibility.named_posts / named_groups), else None"""
    if row.workspace_key is None:
        return None
    try:
        node = Node.parse(row.workspace_key)
    except ValueError:
        return None
    if node.kind == "root":
        return node             # its name is the application's
    named = visibility.named_posts if node.kind == "post" else visibility.named_groups
    return node if named is None or node.entity_id in named else None


async def _usernames(session: AsyncSession, user_ids: Iterable[int]) -> Dict[int, str]:
    """One query; plain columns (never the User entity: its presence properties read user_sessions)"""
    ids = sorted(set(user_ids))
    if not ids:
        return {}
    return dict((await session.exec(select(User.id, User.username).where(col(User.id).in_(ids)))).all())


async def _node_names(session: AsyncSession, nodes: Iterable[Node]) -> Dict[Tuple[str, int], str]:
    """(kind, id) -> name of the posts and groups, one query"""
    nodes = list(nodes)
    posts = sorted({node.entity_id for node in nodes if node.kind == "post"})
    groups = sorted({node.entity_id for node in nodes if node.kind == "group"})
    parts = []
    if posts:
        parts.append(select(literal("post").label("kind"), Post.id, Post.name).where(col(Post.id).in_(posts)))
    if groups:
        parts.append(select(literal("group").label("kind"), ScopeGroup.id, ScopeGroup.name)
                     .where(col(ScopeGroup.id).in_(groups)))
    if not parts:
        return {}
    query = parts[0] if len(parts) == 1 else union_rows(parts[0].union_all(parts[1]))
    return {(kind, node_id): name for kind, node_id, name in (await session.exec(query)).all()}


def _message(details: Optional[Dict[str, Any]]) -> Optional[str]:
    message = details.get("message") if isinstance(details, dict) else None
    return message if isinstance(message, str) else None


async def entries_of(session: AsyncSession, rows: List[AuditLog], visibility: AuditVisibility) -> List[AuditEntry]:
    """The rows as the reader sees them (two more reads: the actors' usernames and the names of the scope nodes)"""
    nodes = {row.id: _node(row) for row in rows}
    workspaces = {row.id: _named_workspace(row, visibility) for row in rows}
    usernames = await _usernames(session, (row.user_id for row in rows if row.user_id is not None))
    names = await _node_names(session, (node for node in (*nodes.values(), *workspaces.values()) if node is not None))

    def scope_of(node: Optional[Node]) -> Optional[AuditScope]:
        if node is None:
            return None
        if node.kind == "root":
            return AuditScope(kind="root", id=None, name=settings.app.name)
        return AuditScope(kind=node.kind, id=node.entity_id, name=names.get((node.kind, node.entity_id)))

    device = visibility.device_fields
    return [AuditEntry(
        id=row.id, created_at=row.created_at, event=row.event, category=row.category, action=row.action,
        resource_type=row.resource_type, resource_id=row.resource_id, params=row.params, message=_message(row.details),
        details=row.details if isinstance(row.details, dict) else None,
        actor=None if row.user_id is None else AuditActor(id=row.user_id, username=usernames.get(row.user_id)),
        scope=scope_of(nodes[row.id]), workspace=scope_of(workspaces[row.id]), success=row.success, old_values=row.old_values, new_values=row.new_values,
        request_id=row.request_id,
        ip_address=row.ip_address if device else None, user_agent=row.user_agent if device else None,
        session_id=row.session_id if device else None, request_url=row.request_url if device else None,
    ) for row in rows]


async def list_entries(session: AsyncSession, criteria: AuditCriteria, visibility: AuditVisibility,
                       tree: ScopeTree) -> List[AuditEntry]:
    """A page of the rows the caller may see that match the criteria (tree: the scope tree of the request, for
    group_ids / corps_ids / brigade_ids), newest first by default. Three queries."""
    query = AuditFilterService.apply_filters(select(AuditLog), criteria, visibility, tree)
    rows = list((await session.exec(query)).all())
    return await entries_of(session, rows, visibility)


async def entry_exists(session: AsyncSession, audit_id: int) -> bool:
    """A row with the id exists, visible or not (tells a hidden entry from a missing one)"""
    return (await session.exec(select(AuditLog.id).where(col(AuditLog.id) == audit_id))).first() is not None


async def get_entry(session: AsyncSession, audit_id: int, visibility: AuditVisibility) -> Optional[AuditEntry]:
    """One row by id, None when there is none or the caller may not see it (entry_exists tells which)"""
    row = (await session.exec(
        select(AuditLog).where(col(AuditLog.id) == audit_id, visible_clause(visibility)))).first()
    if row is None:
        return None
    (entry,) = await entries_of(session, [row], visibility)
    return entry
