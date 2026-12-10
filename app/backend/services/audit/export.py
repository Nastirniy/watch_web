"""The export of the audit log: every row the caller may export that matches the list's criteria, read in chunks.

plan_export reads once, on the request's session, how many rows match and the last id among them; the route writes
the audit.export row with that count and commits before the first byte leaves. export_chunks then reads exactly
those rows (ids up to the last one: a row written meanwhile, the export's own included, is not in the file), a chunk
of EXPORT_CHUNK at a time by the primary key, each on a short session of its own: the request's session is closed
when the body is streamed, and no transaction stays open while the client reads. The rows are the list's
(AuditFilterService.conditions, entries_of): there is no second filter path. No FastAPI.
"""
from dataclasses import dataclass
from typing import AsyncIterator, List, Optional

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.context import AuthContext
from app.backend.auth.scope import ROOT, Node, ScopeTree
from app.backend.enums.general import Permissions
from app.backend.models.audit import AuditLog
from app.backend.services.audit.query import (
    EVERYTHING,
    AuditCriteria,
    AuditEntry,
    AuditFilterService,
    AuditVisibility,
    entries_of,
)
from app.backend.services.audit.settings import short_session

EXPORT_CHUNK = 1000
COVERAGE_ALL = "all"
COVERAGE_LIMITED = "limited"
# The rights of the two exports: the whole log (system), or the caller's nodes (tree; export.create is the right of
# every data export). EXPORTERS: the permission of each pair that makes an export, the route's requirement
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
    fields; a row without a scope never. A caller whose rights meet nowhere (audit.export without audit.view,
    export.create without audit.view_scope) exports no row: the file is empty, as a list is."""
    if all(auth.has_anywhere(permission) for permission in SYSTEM_EXPORT):
        return EVERYTHING
    view, export = SCOPED_EXPORT
    return AuditVisibility(everything=False, posts=_both(auth.posts_with(view), auth.posts_with(export)),
                           groups=_both(auth.groups_with(view), auth.groups_with(export)), device_fields=False)


def export_scope(visibility: AuditVisibility, tree: ScopeTree) -> Optional[Node]:
    """Where the audit.export row lies: nowhere for the whole log (a system-wide event) and for a caller who may
    export nothing, else the lowest node holding every post and group the caller may export (the root for a grant
    there), so the readers of that node, the caller among them, see the row and nobody below it does"""
    if visibility.everything:
        return None
    if visibility.posts is None or visibility.groups is None:
        return ROOT
    if not visibility.posts and not visibility.groups:
        return None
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
