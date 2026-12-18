"""Audit log entries in v1: one model per event of the catalog (enums/audit.py), built like the problem models
(errors/openapi.py problem_models): <CamelCode>AuditEntry with event: Literal[code] and params: <CamelCode>AuditParams
(typed params; an optional param is absent, never null). AuditEntryResponse is their union, discriminated by event,
so openapi-typescript narrows params by event. Rows the catalog cannot describe (no event, an unknown code, params
that do not fit the event: rows written before the catalog) are served as legacy.unknown, with the stored code in
params.stored_event (when it is not legacy.unknown itself) and the stored details object in params.details. Values are
served as stored: these models never strip or unescape strings."""
import csv
import dataclasses
import io
import json
from functools import lru_cache
from typing import TYPE_CHECKING, Annotated, Any, Dict, List, Literal, Optional, Tuple, Union

from pydantic import (
    ConfigDict,
    Field,
    ValidationError,
    create_model,
)

from app.backend.api.shared.openapi_docs import header
from app.backend.api.v1.models.query.audit import AuditEventCode
from app.backend.auth.tree.scope import NodeKind
from app.backend.enums.audit import ALWAYS_WRITTEN, SWITCHABLE, AuditCategory, AuditEvent, audit_event, is_switchable
from app.backend.errors.coded import is_optional
from app.backend.services.audit.query import AuditEntry
from app.backend.services.audit.settings import AuditSettings
from app.backend.utils.validators import AbsentModel, ResponseDatetime, ResponseModel

_CODE_DOC = "Key of exactly this message in the localization package"
_DEVICE = "null without audit.view (it identifies a device)"


class AuditModel(ResponseModel):
    """Base of the audit response models: values as stored (no strip, no unescape: a record is never rewritten)"""
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class AuditActorResponse(AuditModel):
    """Who acted"""
    id: int
    username: Optional[str] = Field(description="The username now; null for an id no user has")


class AuditScopeResponse(AuditModel):
    """The node of the scope tree the event happened at"""
    kind: NodeKind
    id: Optional[int] = Field(description="Id of the group or the post; null at the root")
    name: Optional[str] = Field(description="Name of the group or the post now; the application name at the root")


class AuditParamsBase(AbsentModel):
    """What the message of the event needs, as it was when the row was written"""
    model_config = ConfigDict(extra="ignore")


class AuditEntryBase(AuditModel):
    """The fields every audit entry has"""
    id: int
    created_at: ResponseDatetime
    category: AuditCategory
    actor: Optional[AuditActorResponse] = Field(description="Who acted; null for the system or an anonymous caller")
    resource_type: str
    resource_id: Optional[int]
    scope: Optional[AuditScopeResponse] = Field(description="Where the event happened; null for a system-wide event")
    workspace: Optional[AuditScopeResponse] = Field(
        description="The node the client was working in when it asked (X-Workspace), independent of where the event "
                    "happened; null without the header, and for a node outside what you may name: with audit.view_scope a "
                    "post where it is in effect or a group node_named with it, the root always")
    success: bool
    old_values: Optional[Dict[str, Any]]
    new_values: Optional[Dict[str, Any]]
    request_id: Optional[str] = Field(description="X-Request-ID of the request that wrote the row")
    ip_address: Optional[str] = Field(description=_DEVICE)
    user_agent: Optional[str] = Field(description=_DEVICE)
    session_id: Optional[str] = Field(description=_DEVICE)
    request_url: Optional[str] = Field(description=_DEVICE)


def _camel(code: str) -> str:
    return "".join(part.capitalize() for part in code.replace(".", "_").split("_"))


@lru_cache(maxsize=None)
def _params_model(event: AuditEvent) -> type[AuditParamsBase]:
    """The params model of an event (the params of its entry model)"""
    fields: Dict[str, Any] = {name: (annotation, None) if is_optional(annotation) else (annotation, ...)
                              for name, annotation in event.params.items()}
    model = create_model(f"{_camel(event.code)}AuditParams", __base__=AuditParamsBase, **fields)
    model.__doc__ = f"Params of {event.code} ({event.title})"
    return model


def _entry_model(event: AuditEvent) -> type[AuditEntryBase]:
    model = create_model(
        f"{_camel(event.code)}AuditEntry", __base__=AuditEntryBase,
        event=(Literal[event.code], Field(description=_CODE_DOC)),
        params=(_params_model(event), ...),
    )
    model.__doc__ = f"{event.title} (event {event.code}, category {event.category.value})"
    return model


@lru_cache(maxsize=None)
def audit_event_models() -> Dict[AuditEvent, type[AuditEntryBase]]:
    """One entry model per event of the catalog"""
    return {event: _entry_model(event) for event in AuditEvent}


# D3: the response type is built at runtime from the catalog (one create_model per event, their union discriminated
# by event), which the type checker cannot read; it sees the base of every entry model, the runtime keeps the union
# (the OpenAPI document is that of the union)
if TYPE_CHECKING:
    AuditEntryResponse = AuditEntryBase
else:
    AuditEntryResponse = Annotated[Union[tuple(audit_event_models().values())], Field(discriminator="event")]


class AuditEventResponse(AuditModel):
    """An event of the catalog (its params are typed in its <CamelCode>AuditParams schema)"""
    code: AuditEventCode = Field(description=_CODE_DOC)
    category: AuditCategory
    switchable: bool = Field(description="The event stops being written when its category is switched off: false for "
                                         "the category audit and for the events marked always_written")
    always_written: bool = Field(description="Written whatever the switch of its category (security alerts, grants, "
                                             "the only record of rows removed for good): cannot be switched off")
    title: str = Field(description="English fallback text")


def audit_event_to_response(event: AuditEvent) -> AuditEventResponse:
    return AuditEventResponse(code=event.code, category=event.category, switchable=is_switchable(event),
                              always_written=event in ALWAYS_WRITTEN, title=event.title)


class AuditCategorySettingsResponse(AuditModel):
    """The settings of one audit category"""
    category: AuditCategory
    enabled: bool = Field(description="The events of the category are written (always true for audit)")
    switchable: bool = Field(description="The category can be switched off (every category but audit)")
    always_written: List[AuditEventCode] = Field(description="Events of the category written even while it is off")
    retention_days: Optional[int] = Field(description="Rows older than this many days are removed by the daily "
                                                      "retention run, archived to a file first; null: kept")
    updated_at: Optional[ResponseDatetime] = Field(description="When the settings of the category last changed; null: "
                                                               "never")
    updated_by: Optional[int] = Field(description="Id of the user who changed them last")


class AuditSettingsResponse(AuditModel):
    """The switch and the retention of every audit category. A change reaches every process within
    cache_seconds (each caches the settings that long)."""
    min_purge_age_days: int = Field(description="The youngest rows a purge may remove, the same for every category: "
                                                "the lowest retention_days accepted")
    cache_seconds: int = Field(description="How long a process may keep writing by the previous settings")
    categories: List[AuditCategorySettingsResponse]


def audit_settings_to_response(settings: AuditSettings, min_purge_age_days: int,
                               cache_seconds: int) -> AuditSettingsResponse:
    """The settings of every category, in the order of the catalog"""
    return AuditSettingsResponse(min_purge_age_days=min_purge_age_days, cache_seconds=cache_seconds, categories=[
        AuditCategorySettingsResponse(
            category=category, enabled=settings.enabled(category), switchable=category in SWITCHABLE,
            always_written=[event.code for event in AuditEvent
                            if event.category is category and event in ALWAYS_WRITTEN and category in SWITCHABLE],
            retention_days=settings.retention_days(category), updated_at=settings.of(category).updated_at,
            updated_by=settings.of(category).updated_by)
        for category in AuditCategory])


# Params of legacy.unknown the read API fills from the row itself (never stored: create_audit_log refuses the event)
_SERVED_PARAMS = ("stored_event", "details")


def _served(entry: AuditEntry) -> Tuple[AuditEvent, Union[AuditParamsBase, Dict[str, Any]]]:
    """(event, params) the entry is served as: its own event when its params fit, legacy.unknown otherwise. A
    legacy.unknown entry carries the stored details object and, when the row holds another code, that code
    (stored_event)."""
    event = audit_event(entry.event) if entry.event else None
    if event is not None:
        params_model = _params_model(event)
        stored = dict(entry.params) if isinstance(entry.params, dict) else {}
        if event is AuditEvent.LEGACY_UNKNOWN:
            for name in _SERVED_PARAMS:
                stored.pop(name, None)
            if entry.details is not None:
                stored["details"] = entry.details
        try:
            return event, params_model.model_validate(stored)
        except ValidationError:
            pass
    legacy: Dict[str, Any] = {"action": entry.action, "resource_type": entry.resource_type}
    if entry.message is not None:
        legacy["message"] = entry.message
    if entry.event is not None and entry.event != AuditEvent.LEGACY_UNKNOWN.code:
        legacy["stored_event"] = entry.event
    if entry.details is not None:
        legacy["details"] = entry.details
    return AuditEvent.LEGACY_UNKNOWN, legacy


def audit_entry_to_response(entry: AuditEntry) -> AuditEntryBase:
    """The response model of one entry (services/audit/query.py AuditEntry)"""
    event, params = _served(entry)
    category = entry.category if entry.category in {c.value for c in AuditCategory} else event.category.value
    return audit_event_models()[event].model_validate({
        "id": entry.id, "created_at": entry.created_at, "event": event.code, "category": category,
        "actor": None if entry.actor is None else dataclasses.asdict(entry.actor),
        "resource_type": entry.resource_type, "resource_id": entry.resource_id,
        "scope": None if entry.scope is None else dataclasses.asdict(entry.scope),
        "workspace": None if entry.workspace is None else dataclasses.asdict(entry.workspace),
        "success": entry.success, "old_values": entry.old_values, "new_values": entry.new_values,
        "request_id": entry.request_id, "ip_address": entry.ip_address, "user_agent": entry.user_agent,
        "session_id": entry.session_id, "request_url": entry.request_url, "params": params,
    })


def audit_entries_to_response(entries: List[AuditEntry]) -> List[AuditEntryBase]:
    return [audit_entry_to_response(entry) for entry in entries]


# ------------------------------------------------------------------ the export file

# The columns of the CSV export: the members of an entry, actor and scope flattened, the JSON members as JSON texts
AUDIT_CSV_COLUMNS = ("id", "created_at", "event", "category", "resource_type", "resource_id", "success", "actor_id",
                     "actor_username", "scope_kind", "scope_id", "scope_name", "request_id", "ip_address",
                     "user_agent", "session_id", "request_url", "params", "old_values", "new_values", "workspace_kind",
                     "workspace_id", "workspace_name")
_JSON_COLUMNS = ("params", "old_values", "new_values")
# A cell that begins with one of these is run as a formula by a spreadsheet (OWASP, CSV injection): such a text gets
# a leading apostrophe. Values of the log come from requests (user agents, names): never trust them in a sheet
_FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")


def audit_export_jsonl(entries: List[AuditEntry]) -> bytes:
    """The entries as JSON lines: each line is the entry as GET /audit-logs/ answers it"""
    return b"".join(audit_entry_to_response(entry).model_dump_json().encode("utf-8") + b"\n" for entry in entries)


def _csv_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))     # begins with { or [: no formula
    text = str(value)
    return "'" + text if isinstance(value, str) and text.startswith(_FORMULA_LEADS) else text


def audit_export_csv(entries: List[AuditEntry], *, header: bool = False) -> bytes:
    """The entries as CSV lines (RFC 4180: CRLF, quotes doubled, UTF-8), after the header line when asked"""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    if header:
        writer.writerow(AUDIT_CSV_COLUMNS)
    for entry in entries:
        served = audit_entry_to_response(entry).model_dump(mode="json")
        actor, scope = served.pop("actor") or {}, served.pop("scope") or {}
        workspace = served.pop("workspace") or {}
        served.update(actor_id=actor.get("id"), actor_username=actor.get("username"), scope_kind=scope.get("kind"),
                      scope_id=scope.get("id"), scope_name=scope.get("name"), workspace_kind=workspace.get("kind"),
                      workspace_id=workspace.get("id"), workspace_name=workspace.get("name"))
        writer.writerow([_csv_cell(served.get(column)) for column in AUDIT_CSV_COLUMNS])
    return buffer.getvalue().encode("utf-8")


AUDIT_EXPORT_HEADERS = {
    "Content-Disposition": header("attachment; the file name carries the time of the export"),
    "Cache-Control": header("no-store: the log is never cached"),
}
