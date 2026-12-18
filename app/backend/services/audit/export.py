"""The export of the audit log: every row the caller may export that matches the list's criteria, read in chunks.

plan_export reads once, on the request's session, how many rows match and the last id among them; the route writes
the audit.export row with that count and commits before the first byte leaves. export_chunks then reads exactly
those rows (ids up to the last one: a row written meanwhile, the export's own included, is not in the file), a chunk
of EXPORT_CHUNK at a time by the primary key, each on a short session of its own: the request's session is closed
when the body is streamed, and no transaction stays open while the client reads. The rows are the list's
(AuditFilterService.conditions, entries_of): there is no second filter path. No FastAPI.
"""
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, List, Optional

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import ROOT, Node, ScopeTree
from app.backend.enums.general import Permissions
from app.backend.models.audit import AuditLog
from app.backend.services.audit.query import (
    EVERYTHING,
    AuditCriteria,
    AuditEntry,
    AuditFilterService,
    AuditVisibility,
    entries_of,
    named_workspaces,
)

EXPORT_CHUNK = 1000
COVERAGE_ALL = "all"
COVERAGE_LIMITED = "limited"
# The rights of the two exports: the whole log (system), or the caller's nodes (tree; export.create is the right of
# every data export). EXPORTERS: the permission of each pair that makes a reader an exporter
SYSTEM_EXPORT = (Permissions.AUDIT_VIEW, Permissions.AUDIT_EXPORT)
SCOPED_EXPORT = (Permissions.AUDIT_VIEW_SCOPE, Permissions.EXPORT_CREATE)
EXPORTERS = (Permissions.AUDIT_EXPORT, Permissions.EXPORT_CREATE)


def _both(first: Optional[frozenset[int]], second: Optional[frozenset[int]]) -> Optional[frozenset[int]]:
    """The ids in both sets; None is every id"""
    if first is None:
        return second
    return first if second is None else first & second


def export_visibility(auth: AuthContext) -> AuditVisibility:
    """The rows the caller may export: never a row the caller may not read. audit.view and audit.export (system):
    every row and every column. Otherwise the rows of the posts and groups where audit.view_scope and export.create
    are both in effect (the rule of visibility_of for each right, then the nodes in both), without the device
    fields; a row without a scope never. A caller whose rights meet nowhere exports nothing
    (missing_export_permission)."""
    if all(auth.has_anywhere(permission) for permission in SYSTEM_EXPORT):
        return EVERYTHING
    view, export = SCOPED_EXPORT
    named_posts, named_groups = named_workspaces(auth, SCOPED_EXPORT)   # the rights of the rows and filters
    return AuditVisibility(everything=False, posts=_both(auth.posts_with(view), auth.posts_with(export)),
                           groups=_both(auth.groups_with(view), auth.groups_with(export)), device_fields=False,
                           named_posts=named_posts, named_groups=named_groups)


def missing_export_permission(auth: AuthContext, visibility: AuditVisibility) -> Optional[Permissions]:
    """The export right a reader of the log lacks, None when visibility (export_visibility) holds a node: audit.export
    for the system reader (audit.view), else export.create, which must be in effect where audit.view_scope is (a
    reader holding both at different nodes lacks it where it counts)"""
    if visibility.everything or visibility.posts is None or visibility.groups is None:
        return None
    if visibility.posts or visibility.groups:
        return None
    return Permissions.AUDIT_EXPORT if auth.has_anywhere(Permissions.AUDIT_VIEW) else Permissions.EXPORT_CREATE


def export_scope(visibility: AuditVisibility, tree: ScopeTree) -> Optional[Node]:
    """Where the audit.export row lies: nowhere for the whole log (a system-wide event, read with audit.view), else
    the lowest node holding every post and group the caller may export (the root for a grant there). The row says
    that data of everything below that node left, so it is read by whoever reads the log of that whole node, and by
    nobody below it. The caller reads it only when that node is one of the caller's own: an exporter whose nodes lie
    in several branches (two brigades of one corps) does not see the row of the export, which lies at their common
    ancestor."""
    if visibility.everything:
        return None
    if visibility.posts is None or visibility.groups is None:
        return ROOT
    return tree.lowest_common_node(visibility.posts, visibility.groups)


@dataclass(frozen=True)
class ExportPlan:
    """What one export holds: the rows matching criteria the caller may export, with ids up to max_id"""
    criteria: AuditCriteria
    visibility: AuditVisibility
    tree: ScopeTree
    row_count: int
    max_id: Optional[int]       # None: no row

    @property
    def coverage(self) -> str:
        return COVERAGE_ALL if self.visibility.everything else COVERAGE_LIMITED


async def plan_export(session: AsyncSession, criteria: AuditCriteria, visibility: AuditVisibility,
                      tree: ScopeTree) -> ExportPlan:
    """One read: the number of rows of the export and the last id among them"""
    count, last = (await session.exec(AuditFilterService.conditions(
        select(func.count(), func.max(col(AuditLog.id))).select_from(AuditLog), criteria, visibility, tree))).one()
    return ExportPlan(criteria=criteria, visibility=visibility, tree=tree, row_count=int(count), max_id=last)


@asynccontextmanager
async def short_session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """A session of its own on the engine of session, closed at the end. The export reads its chunks so: by then
    the request's session has given its connection back (the row is committed), so a chunk holds one connection of
    the request pool at a time and none while the client reads."""
    async with AsyncSession(session.bind, expire_on_commit=False) as own:
        yield own


async def export_chunks(session: AsyncSession, plan: ExportPlan) -> AsyncIterator[List[AuditEntry]]:
    """The entries of the plan, EXPORT_CHUNK at a time, in the order of its criteria (newest first by default). Only
    the engine of session is used: every chunk is read on a short session of its own, so session may be closed
    (the request's is, while the body is streamed)."""
    if plan.max_id is None:
        return
    newest_first = AuditFilterService.newest_first(plan.criteria)
    identifier = col(AuditLog.id)
    last: Optional[int] = None
    while True:
        query = AuditFilterService.conditions(select(AuditLog), plan.criteria, plan.visibility, plan.tree).where(
            identifier <= plan.max_id)
        if last is not None:
            query = query.where(identifier < last if newest_first else identifier > last)
        query = query.order_by(identifier.desc() if newest_first else identifier.asc()).limit(EXPORT_CHUNK)
        async with short_session(session) as own:
            rows = list((await own.exec(query)).all())
            entries = await entries_of(own, rows, plan.visibility)
        if entries:
            yield entries
            last = rows[-1].id
        if len(rows) < EXPORT_CHUNK:
            return
