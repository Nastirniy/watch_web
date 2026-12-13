"""AuditFilterParams - the filters of the audit log list (services/audit/query.py AuditCriteria, the same names);
AuditExportParams - the same filters for the export. Both take them from AuditFilterFields: a filter is declared
once. AuditEventCode (every code of the catalog) lives here; the response models of v1 import it."""
from typing import TYPE_CHECKING, Annotated, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.enums.audit import AuditCategory, AuditEvent, AuditExportFormat
from app.backend.enums.errors import FieldErrorCode
from app.backend.enums.general import SortOrder
from app.backend.errors.coded import invalid
from app.backend.utils.validators import UtcDatetime

if TYPE_CHECKING:
    AuditEventCode = str  # what a static checker can know: every code is a string
else:
    AuditEventCode = Literal[tuple(event.code for event in AuditEvent)]
_NEWEST_FIRST = (SortOrder.DESCENDING, SortOrder.DESCENDING_NULLS_FIRST, SortOrder.DESCENDING_NULLS_LAST)

# The list is ordered by id (newest first by default); before_id pages through it
AuditSortField = Literal["id"]

ResourceType = Annotated[str, Field(max_length=50)]
_SCOPED = (" Ids outside your rights are dropped; none inside answers 403 filter_outside_scope. With audit.view every "
           "known post and group is within; an unknown, 0 or negative id is outside for every reader")
_GROUP_RIGHTS = (" A group is within the rights of audit.view_scope when it lies inside a subtree where you hold "
                 "scope_group.view, or on one path with a node where you hold audit.view_scope; the rows stay those "
                 "you may read.")


class AuditFilterFields(BaseModel):
    """What the audit log is filtered by, in the list and in the export (several given: all must hold)"""

    # A misspelt filter answers 422 instead of widening the result unnoticed
    model_config = ConfigDict(extra="forbid")

    events: Optional[List[AuditEventCode]] = Field(
        default=None, description="Any of these events: ?events=user.login&events=session.logout. Matches the stored "
                                  "event; a row served as legacy.unknown carries it in params.stored_event. "
                                  "legacy.unknown also matches rows without an event or with a code the catalog "
                                  "no longer has")
    categories: Optional[List[AuditCategory]] = Field(default=None, description="Any of these categories: "
                                                                            "?categories=structure&categories=exports")
    user_ids: Optional[List[int]] = Field(default=None, description="Any of these users acted: ?user_ids=1&user_ids=2 "
                                                                    "(only narrows: an id gives nothing outside the "
                                                                    "rows you may read)")
    resource_types: Optional[List[ResourceType]] = Field(default=None, description="Any of these resource types, each "
                                                                                   "exact")
    resource_ids: Optional[List[int]] = Field(default=None, description="Any of these resource ids (only narrows)")
    success: Optional[bool] = Field(default=None, description="Only successful (true) or refused (false) events")
    created_from: Optional[UtcDatetime] = Field(default=None, description="Written at or after")
    created_to: Optional[UtcDatetime] = Field(default=None, description="Written at or before")
    request_id: Optional[str] = Field(default=None, max_length=32, description="X-Request-ID of the request")
    session_id: Optional[str] = Field(default=None, max_length=128,
                                      description="Login session (needs audit.view: matches nothing without it)")
    post_ids: Optional[List[int]] = Field(
        default=None, description="Events at any of these posts: ?post_ids=1&post_ids=2. A post where audit.view_scope "
                                  "is not in effect is outside the rights of audit.view_scope." + _SCOPED)
    group_ids: Optional[List[int]] = Field(
        default=None, description="Events at any of these scope groups (any kind) or anywhere below them (the tree as "
                                  "it is now)." + _GROUP_RIGHTS + _SCOPED)
    corps_ids: Optional[List[int]] = Field(
        default=None, description="Events in any of these corps (their brigades and posts included); an id of another "
                                  "kind gives nothing." + _GROUP_RIGHTS + _SCOPED)
    brigade_ids: Optional[List[int]] = Field(
        default=None, description="Events in any of these brigades (their posts included); an id of another kind gives "
                                  "nothing." + _GROUP_RIGHTS + _SCOPED)
    workspace_post_ids: Optional[List[int]] = Field(
        default=None, description="Events of requests made in any of these posts as the workspace (X-Workspace): "
                                  "exactly that post, wherever the event happened. The rights of post_ids apply." + _SCOPED)
    workspace_group_ids: Optional[List[int]] = Field(
        default=None, description="Events of requests made in any of these groups as the workspace (X-Workspace): "
                                  "exactly that group, not what lies below it, wherever the event happened. The rights "
                                  "of group_ids apply." + _GROUP_RIGHTS + _SCOPED)


class AuditFilterParams(AuditFilterFields, BaseFilterParams):
    """Filters of GET /audit-logs/ (several given: all must hold)"""

    sort_by: Optional[AuditSortField] = Field(default=None, description="Field to sort by (id)")
    sort_order: SortOrder = Field(default=SortOrder.DESCENDING, description="Sort order; newest first by default")
    before_id: Optional[int] = Field(default=None, ge=1, description="Only entries with a smaller id: the id of the "
                                                                     "last entry of the previous page. It pages by "
                                                                     "itself: only with page 1 and a descending "
                                                                     "sort_order (otherwise 422 "
                                                                     "before_id_needs_first_page_newest_first)")

    @field_validator("before_id")
    @classmethod
    def keyset_alone(cls, value: Optional[int], info: ValidationInfo) -> Optional[int]:
        """A keyset next to an offset or an ascending order would skip or repeat rows unnoticed"""
        if value is not None and (info.data.get("page", 1) != 1 or info.data.get("sort_order") not in _NEWEST_FIRST):
            raise invalid(FieldErrorCode.BEFORE_ID_NEEDS_FIRST_PAGE_NEWEST_FIRST)
        return value


class AuditExportParams(AuditFilterFields):
    """Filters of GET /audit-logs/export: the filters of the list (the same names, the same meaning), every matching
    entry in one file. No paging: the file is streamed"""

    sort_order: SortOrder = Field(default=SortOrder.DESCENDING, description="Order by id; newest first by default")
    format: AuditExportFormat = Field(
        default=AuditExportFormat.JSONL,
        description="jsonl: one JSON object per line, the entries as GET /audit-logs/ answers them; csv: RFC 4180 "
                    "with a header line, the params and the old / new values as JSON texts")

    def list_params(self) -> AuditFilterParams:
        """The same filters as the list takes them (the one conversion into the criteria of the service)"""
        return AuditFilterParams.model_validate(self.model_dump(exclude={"format"}, exclude_unset=True))
