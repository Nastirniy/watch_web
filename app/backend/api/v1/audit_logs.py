"""The audit log: the entries (one model per event), one entry, the export, the event catalog, the category settings. audit.view
(system) reads every row and every column; audit.view_scope (tree) reads the rows of the nodes where it is in effect,
without the device fields (services/audit/query.py visibility_of). The settings (the switch and the retention of
every category) are read with audit.view and changed with audit.manage. No route removes a row: the purge runs only
in the audit-purge tool service (cli/audit.py)."""
from datetime import datetime, timezone
from typing import Annotated, AsyncIterator, List, Sequence, TypeVar

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import StreamingResponse

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.helpers.audit_helper import client_info
from app.backend.api.shared.openapi_docs import file_response
from app.backend.api.v1.models.query.audit import AuditExportParams, AuditFilterFields, AuditFilterParams
from app.backend.api.v1.models.request.audit import AuditSettingsUpdate
from app.backend.api.v1.models.response.audit import (
    AUDIT_EXPORT_HEADERS,
    AuditEntryBase,
    AuditEntryResponse,
    AuditEventResponse,
    AuditSettingsResponse,
    audit_entries_to_response,
    audit_entry_to_response,
    audit_event_to_response,
    audit_export_csv,
    audit_export_jsonl,
    audit_settings_to_response,
)
from app.backend.api.v1.models.response.media import FILE_SAFETY_HEADERS
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.access_errors import access_denied
from app.backend.auth.context import AuthContext
from app.backend.auth.require import Require, require
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent, AuditExportFormat
from app.backend.enums.errors import AccessErrorCode, ErrorCode
from app.backend.enums.general import Permissions
from app.backend.enums.media_types import ContentType, Disposition
from app.backend.enums.routes import AuditRoutes
from app.backend.errors.coded import CodedError
from app.backend.errors.openapi import GUARDED, problems
from app.backend.errors.problems import ApiError
from app.backend.services.audit import create_audit_log
from app.backend.services.audit.export import (
    EXPORTERS,
    SCOPED_EXPORT,
    ExportPlan,
    export_chunks,
    export_scope,
    export_visibility,
    missing_export_permission,
    plan_export,
)
from app.backend.services.audit.query import (
    AuditFilterService,
    AuditVisibility,
    entry_exists,
    get_entry,
    list_entries,
    visibility_of,
)
from app.backend.services.audit.settings import (
    SETTINGS_CACHE_TTL_SECONDS,
    AuditSettings,
    CategoryChange,
    change_audit_settings,
    read_audit_settings,
    store_audit_settings,
)
from app.backend.services.files.serve import file_headers
from app.backend.utils.row_locks import start_write

router = APIRouter(prefix=AuditRoutes.BASE.value, tags=[AuditRoutes.tag()])

READERS = (Permissions.AUDIT_VIEW, Permissions.AUDIT_VIEW_SCOPE)
# The rights a reader reads its rows by (visibility_of): the system view audit.view (held at the root, so every known
# post and group is within), a scoped reader audit.view_scope (a post where it is in effect, a group node_named with it)
SYSTEM_RIGHTS = (Permissions.AUDIT_VIEW,)
SCOPED_RIGHTS = (Permissions.AUDIT_VIEW_SCOPE,)


FiltersT = TypeVar("FiltersT", bound=AuditFilterFields)
EXPORT_FORMATS = {AuditExportFormat.JSONL: (ContentType.NDJSON, "jsonl"), AuditExportFormat.CSV: (ContentType.TEXT_CSV, "csv")}


def narrow_scope_filters(auth: AuthContext, visibility: AuditVisibility, filters: FiltersT,
                         scoped_rights: Sequence[Permissions] = SCOPED_RIGHTS) -> FiltersT:
    """The owner rule of the scope filters (post_ids, group_ids, corps_ids, brigade_ids), the same for every reader:
    the ids within stay, the others are dropped, a field with none inside answers 403 filter_outside_scope (an unknown,
    0 or negative id is outside for everyone). The system view (audit.view, held at the root through a system role):
    every known post and group is within. A scoped reader: a post where audit.view_scope is in effect (the posts
    visibility_of reads), a group when node_named holds with audit.view_scope (inside a subtree where scope_group.view
    is held, or on one path with a node where audit.view_scope is held: a corps above the caller's brigade narrows to
    the rows of that brigade). workspace_post_ids and workspace_group_ids follow the same rule. The rows stay those of
    visibility_of whatever is kept. scoped_rights: the rights of a
    scoped reader when the route needs more than the view (the export: export.create too, each in effect)."""
    rights = SYSTEM_RIGHTS if visibility.everything else tuple(scoped_rights)
    return AccessControlService.narrow_scope_filters(auth, filters, posts=rights, records=rights,
                                                     workspace_filters=True)


@router.get(AuditRoutes.ROOT.value, response_model=List[AuditEntryResponse],
            responses=problems(AccessErrorCode.FILTER_OUTSIDE_SCOPE, *GUARDED))
async def list_audit_entries(
        filters: Annotated[AuditFilterParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(any=READERS))],
) -> List[AuditEntryBase]:
    """Audit entries, newest first; the next page: before_id = the id of the last entry. params of each entry are
    typed by its event; legacy.unknown is a row written before the event catalog.

    audit.view: every entry. audit.view_scope: the entries of the posts where it is in effect and of the groups
    inside the subtrees where it is held (the root ones only held at the root; system entries never), the device
    fields null. post_ids / group_ids / corps_ids / brigade_ids keep the ids within the caller's rights (audit.view:
    every known post and group) and drop the others; 403 filter_outside_scope when a field has none inside (an unknown,
    0 or negative id alone, for every reader)."""
    visibility = visibility_of(auth)
    filters = narrow_scope_filters(auth, visibility, filters)
    entries = await list_entries(session, AuditFilterService.criteria(filters), visibility, auth.tree)
    return audit_entries_to_response(entries)


@router.get(AuditRoutes.EVENTS.value, responses=problems(*GUARDED))
async def list_audit_events(
        auth: Annotated[AuthContext, Depends(require(any=READERS))],
) -> List[AuditEventResponse]:
    """The event catalog: every code with its category, whether it stops being written when its category is switched
    off (switchable) and whether it is written whatever the switch says (always_written)"""
    return [audit_event_to_response(event) for event in AuditEvent]


async def _export_body(plan: ExportPlan, session: SessionDep, export_format: AuditExportFormat) -> AsyncIterator[bytes]:
    """The file, a chunk of entries at a time (the CSV header first, also for an empty file)"""
    if export_format is AuditExportFormat.CSV:
        yield audit_export_csv([], header=True)
    async for entries in export_chunks(session, plan):
        yield audit_export_csv(entries) if export_format is AuditExportFormat.CSV else audit_export_jsonl(entries)


@router.get(
    AuditRoutes.EXPORT.value,
    response_class=StreamingResponse,
    responses={
        **file_response("The entries: JSON lines (each line an entry of GET /audit-logs/) or CSV",
                        [ContentType.NDJSON, ContentType.TEXT_CSV], {**AUDIT_EXPORT_HEADERS, **FILE_SAFETY_HEADERS}),
        **problems(AccessErrorCode.FILTER_OUTSIDE_SCOPE, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *GUARDED),
    },
)
async def export_audit_entries(
        request: Request,
        filters: Annotated[AuditExportParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(any=READERS))],
) -> StreamingResponse:
    """The audit entries matching the filters of GET /audit-logs/ as one file, streamed: format jsonl (one entry per
    line, the models of the list) or csv (a header line; params, old_values and new_values as JSON texts; a text a
    spreadsheet would run as a formula gets a leading apostrophe). No paging: every matching entry, newest first
    (sort_order).

    For the readers of the log who also hold an export right. audit.view with audit.export (system): every entry,
    the device fields included. Otherwise audit.view_scope with export.create: the entries of the posts and groups
    where both are in effect, the device fields empty, system entries never. A reader whose rights meet nowhere
    answers 403 permission_required_for_action (permission: audit.export for a holder of audit.view, else
    export.create) and nothing is written. The scope filters follow the list's rule with the rights of the export
    (403 filter_outside_scope when a field has none inside).

    Every export writes one audit.export entry (category audit, never switched off: format, row count, coverage, the
    filters as narrowed) before the first byte; the file holds exactly the entries counted then (one written
    meanwhile, the export's own included, is in the next export). Cache-Control: no-store."""
    visibility = export_visibility(auth)
    missing = missing_export_permission(auth, visibility)
    if missing is not None:
        raise access_denied(AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, required=Require.of(any=EXPORTERS),
                            missing=[missing.value], permission=missing.value, action="audit log export")
    filters = narrow_scope_filters(auth, visibility, filters, SCOPED_EXPORT)
    criteria = AuditFilterService.criteria(filters.list_params())
    plan = await plan_export(session, criteria, visibility, auth.tree)
    # The audit row: the count ended its read first (start_write); committed before the first byte leaves
    await start_write(session)
    await create_audit_log(
        session, AuditEvent.AUDIT_EXPORT,
        params={"export_format": filters.format.value, "row_count": plan.row_count, "coverage": plan.coverage},
        scope=export_scope(visibility, auth.tree), user_id=auth.user.id,
        new_values={"filters": filters.model_dump(mode="json", exclude_defaults=True)}, **client_info(request, auth))
    await session.commit()

    content_type, extension = EXPORT_FORMATS[filters.format]
    filename = f"audit_log_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.{extension}"
    return StreamingResponse(
        _export_body(plan, session, filters.format),
        headers={**file_headers(content_type=content_type.value, filename=filename,
                                disposition=Disposition.ATTACHMENT, etag=None),
                 "Cache-Control": "no-store"})


def _settings_response(stored: AuditSettings) -> AuditSettingsResponse:
    return audit_settings_to_response(stored, settings.audit.min_purge_age_days, int(SETTINGS_CACHE_TTL_SECONDS))


@router.get(AuditRoutes.SETTINGS.value, responses=problems(*GUARDED))
async def get_audit_settings(
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.AUDIT_VIEW]))],
) -> AuditSettingsResponse:
    """The switch and the retention of every audit category, as stored now (audit.view).

    A category that is off writes no row, except its always_written events; the category audit is never off. Rows
    older than retention_days are removed by the daily retention run of the server (archived to a file first, never
    younger than min_purge_age_days); no route removes a row. A change reaches every process within cache_seconds."""
    return _settings_response(await read_audit_settings(session))


@router.patch(AuditRoutes.SETTINGS.value,
              responses=problems(ErrorCode.AUDIT_CATEGORY_NOT_SWITCHABLE, ErrorCode.AUDIT_PURGE_TOO_RECENT, *GUARDED))
async def update_audit_settings(
        request: Request,
        body: AuditSettingsUpdate,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.AUDIT_VIEW, Permissions.AUDIT_MANAGE]))],
) -> AuditSettingsResponse:
    """Change the switch or the retention of audit categories (audit.view and audit.manage); answers every category.

    Only the categories and members sent change; retention_days null clears the retention. Switching the category
    audit off answers 422 audit_category_not_switchable; a retention_days below min_purge_age_days answers 422
    audit_purge_too_recent (category_name, min_days). A change writes one audit.settings_update row (category audit:
    always written) with the values before and after; a request that changes nothing writes none. The other
    processes follow within cache_seconds. Events (the real-time stream) are published whatever the switches say."""
    changes = [CategoryChange(category=item.category, enabled=item.enabled, retention_days=item.retention_days,
                              keep_retention="retention_days" not in item.model_fields_set)
               for item in body.categories]
    try:
        change = await change_audit_settings(session, changes, actor_id=auth.user.id,
                                             min_purge_age_days=settings.audit.min_purge_age_days)
    except CodedError as exc:
        raise ApiError.from_coded(exc) from exc
    if change.after:
        await create_audit_log(
            session, AuditEvent.AUDIT_SETTINGS_UPDATE, params={"category_names": change.category_names},
            user_id=auth.user.id, old_values=change.before, new_values=change.after, **client_info(request, auth))
        await session.commit()
        store_audit_settings(change.settings)
    else:
        await session.rollback()
    return _settings_response(change.settings)


@router.get(AuditRoutes.ENTRY_BY_ID.value, response_model=AuditEntryResponse,
            responses=problems(ErrorCode.AUDIT_ENTRY_NOT_FOUND, AccessErrorCode.AUDIT_ENTRY_ACCESS_DENIED, *GUARDED))
async def get_audit_entry(
        audit_id: Annotated[int, Path(ge=1)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(any=READERS))],
) -> AuditEntryBase:
    """One audit entry; one that exists outside the caller's scope (audit.view_scope) answers 403"""
    visibility = visibility_of(auth)
    entry = await get_entry(session, audit_id, visibility)
    if entry is not None:
        return audit_entry_to_response(entry)
    if await entry_exists(session, audit_id):
        names = [permission.value for permission in READERS]
        raise access_denied(AccessErrorCode.AUDIT_ENTRY_ACCESS_DENIED, required=Require.of(any=READERS),
                            missing=names, audit_id=audit_id)
    raise ApiError(ErrorCode.AUDIT_ENTRY_NOT_FOUND, audit_id=audit_id)
