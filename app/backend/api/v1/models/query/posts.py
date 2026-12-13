"""
PostFilterParams - Strongly typed filter parameters for Post
"""

from typing import List, Literal, Optional

from pydantic import Field, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.utils.validators import SecurityValidators, UtcDatetime

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
PostSortField = Literal["id", "name", "code", "city", "created_at", "updated_at", "last_user_activity_at", "is_active", "online_user_count", "user_count"]


class PostFilterParams(BaseFilterParams):
    """Filter parameters for Post search"""

    sort_by: Optional[PostSortField] = Field(default=None, description="Field to sort by")

    id: Optional[int] = Field(default=None, description="Exact post ID")
    name: Optional[str] = Field(default=None, description="Exact name")
    name_contains: Optional[str] = Field(default=None, max_length=50, description="Name contains text")
    code: Optional[str] = Field(default=None, description="Exact code")
    code_contains: Optional[str] = Field(default=None, max_length=50, description="Code contains text")
    region: Optional[str] = Field(default=None, description="Exact region: the oblast name of the post's place (its stored text without a place), case and apostrophe forms alike")
    region_contains: Optional[str] = Field(default=None, max_length=50, description="Region contains text")
    city: Optional[str] = Field(default=None, description="Exact city: the city of the post's place (its stored text without a place), case and apostrophe forms alike")
    city_contains: Optional[str] = Field(default=None, max_length=50, description="City contains text")
    description_contains: Optional[str] = Field(default=None, max_length=100, description="Description contains text")
    is_active: Optional[bool] = Field(default=None, description="Filter by active status")
    group_ids: Optional[List[int]] = Field(default=None, description="Posts at or below any of these groups now (a group of any kind: plain, corps, brigade). A group the caller may not be told of (neither inside a subtree where it holds scope_group.view nor on one path with a node where post.view is in effect) is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    corps_ids: Optional[List[int]] = Field(default=None, description="Posts in any of these corps now, their brigades included; an id of another kind gives nothing. A group the caller may not be told of (neither inside a subtree where it holds scope_group.view nor on one path with a node where post.view is in effect) is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    brigade_ids: Optional[List[int]] = Field(default=None, description="Posts in any of these brigades now; an id of another kind gives nothing. A group the caller may not be told of (neither inside a subtree where it holds scope_group.view nor on one path with a node where post.view is in effect) is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    place_ids: Optional[List[int]] = Field(default=None, description="Posts bound to any of these places or to a place under them (an oblast stands for its settlements, Kyiv for its districts), archived places included. Ids that are not places, or that the post list cannot name, only narrow the answer: never an error")
    has_place: Optional[bool] = Field(default=None, description="true: posts bound to a place; false: posts without one")
    has_online_users: Optional[bool] = Field(default=None, description="true: posts with at least one home user online now; false: posts without")
    created_at_from: Optional[UtcDatetime] = Field(default=None, description="Created after")
    created_at_to: Optional[UtcDatetime] = Field(default=None, description="Created before")
    last_user_activity_from: Optional[UtcDatetime] = Field(default=None, description="Latest home user activity after")
    last_user_activity_to: Optional[UtcDatetime] = Field(default=None, description="Latest home user activity before")
    user_count_from: Optional[int] = Field(default=None, ge=0, description="At least this many active, not archived home users (user_count)")
    user_count_to: Optional[int] = Field(default=None, ge=0, description="At most this many active, not archived home users (user_count)")
    include_deleted: bool = Field(default=False, description="Include archived posts (requires post.archive held anywhere; archived posts only where post.archive is in effect)")

    @field_validator("name_contains", "code_contains", "region_contains", "city_contains")
    @classmethod
    def short_text(cls, value: Optional[str]) -> Optional[str]:
        """The free-text rule (single line)"""
        return SecurityValidators.plain_text(value, max_length=50) if value is not None else value

    @field_validator("description_contains")
    @classmethod
    def description_text(cls, value: Optional[str]) -> Optional[str]:
        """The free-text rule (single line)"""
        return SecurityValidators.plain_text(value, max_length=100) if value is not None else value
