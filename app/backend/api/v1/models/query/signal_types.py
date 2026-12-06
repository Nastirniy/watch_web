"""
SignalTypeFilterParams - Strongly typed filter parameters for SignalType
"""

from typing import List, Literal, Optional

from pydantic import Field

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.utils.validators import UtcDatetime

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
SignalTypeSortField = Literal["id", "code", "name", "sort_order", "created_at", "updated_at", "is_active", "category_id"]


class SignalTypeFilterParams(BaseFilterParams):
    """Filter parameters for SignalType search"""

    sort_by: Optional[SignalTypeSortField] = Field(default=None, description="Field to sort by")

    id: Optional[int] = Field(default=None, description="Exact signal type ID")
    code: Optional[str] = Field(default=None, description="Exact code")
    code_contains: Optional[str] = Field(default=None, max_length=50, description="Code contains text")
    name: Optional[str] = Field(default=None, description="Exact name")
    name_contains: Optional[str] = Field(default=None, max_length=50, description="Name contains text")
    description_contains: Optional[str] = Field(default=None, max_length=100, description="Description contains text")
    category_ids: Optional[List[int]] = Field(default=None, description="Signal types of any of these categories: ?category_ids=1&category_ids=2 (only narrows: an unknown id gives nothing)")
    is_active: Optional[bool] = Field(default=None, description="Filter by active status")
    sort_order_from: Optional[int] = Field(default=None, description="Sort order min")
    sort_order_to: Optional[int] = Field(default=None, description="Sort order max")
    created_at_from: Optional[UtcDatetime] = Field(default=None, description="Created after")
    created_at_to: Optional[UtcDatetime] = Field(default=None, description="Created before")

    # --- Soft Delete ---
    include_deleted: bool = Field(default=False, description="Include archived records (requires signal_type.archive)")
