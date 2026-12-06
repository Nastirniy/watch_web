"""
ScopeGroupFilterParams - Strongly typed filter parameters for scope groups
"""

from typing import List, Literal, Optional

from pydantic import Field, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.enums.general import ScopeGroupKind
from app.backend.utils.validators import SecurityValidators, UtcDatetime

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
ScopeGroupSortField = Literal["id", "name", "created_at", "updated_at"]


class ScopeGroupFilterParams(BaseFilterParams):
    """Filter parameters for scope group search"""

    sort_by: Optional[ScopeGroupSortField] = Field(default=None, description="Field to sort by")

    id: Optional[int] = Field(default=None, description="Exact group ID")
    parent_ids: Optional[List[int]] = Field(default=None, description="Direct children of any of these groups. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    kind: Optional[ScopeGroupKind] = Field(default=None, description="Only groups of this kind")
    name_contains: Optional[str] = Field(default=None, max_length=255, description="Name contains text")
    description_contains: Optional[str] = Field(default=None, max_length=100, description="Description contains text")
    created_at_from: Optional[UtcDatetime] = Field(default=None, description="Created after")
    created_at_to: Optional[UtcDatetime] = Field(default=None, description="Created before")

    # --- Soft Delete ---
    include_deleted: bool = Field(default=False, description="Include archived records (requires scope_group.archive)")

    @field_validator("description_contains")
    @classmethod
    def description_text(cls, value: Optional[str]) -> Optional[str]:
        """The free-text rule (single line)"""
        return SecurityValidators.plain_text(value, max_length=100) if value is not None else value
