"""
UserFilterParams - Strongly typed filter parameters for User
"""

from typing import List, Literal, Optional

from pydantic import Field

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.enums.general import UserType
from app.backend.utils.validators import UtcDatetime

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
UserSortField = Literal["id", "username", "username_alias", "created_at", "updated_at", "last_login_at", "is_active", "last_activity_at"]


class UserFilterParams(BaseFilterParams):
    """Filter parameters for User search"""

    sort_by: Optional[UserSortField] = Field(default=None, description="Field to sort by")

    id: Optional[int] = Field(default=None, description="Exact user ID")
    username: Optional[str] = Field(default=None, description="Exact username")
    username_contains: Optional[str] = Field(default=None, max_length=50, description="Username contains text")
    username_alias: Optional[str] = Field(default=None, description="Exact username alias")
    username_alias_contains: Optional[str] = Field(default=None, max_length=50, description="Alias contains text")
    post_ids: Optional[List[int]] = Field(default=None, description="Users attached to any of these posts: ?post_ids=1&post_ids=2; home post there, or a role assignment at it (see membership; membership=home is what PostResponse.user_count counts). A post where user.view is not in effect is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    group_ids: Optional[List[int]] = Field(default=None, description="Users attached to any of these groups (any kind: plain, corps, brigade): home node at or below it (a home post, or a home group that is the group or lies below it), or a role assignment at it or below it (see membership). A group the caller may not be told of (neither inside a subtree where it holds scope_group.view nor on one path with a node where it holds user.view) is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    corps_ids: Optional[List[int]] = Field(default=None, description="Users attached to any of these corps: home node in it (a home post in it, its brigades included, or the corps or a group below it as the home group), or a role assignment at it or below it (see membership); an id of another kind gives nothing. A group the caller may not be told of (neither inside a subtree where it holds scope_group.view nor on one path with a node where it holds user.view) is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    brigade_ids: Optional[List[int]] = Field(default=None, description="Users attached to any of these brigades: home node in it (a home post in it, or the brigade or a group below it as the home group), or a role assignment at it or below it (see membership); an id of another kind gives nothing. A group the caller may not be told of (neither inside a subtree where it holds scope_group.view nor on one path with a node where it holds user.view) is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    membership: Literal["any", "home", "assigned"] = Field(default="any", description="How post_ids, group_ids, corps_ids and brigade_ids match: home (the home node is there: the home post, or the home group at the node or below it), assigned (a role assignment at the node or below it; archived nodes and roles do not count) or any (either). Base roles sit at the home node, so assigned usually includes the home users too. No effect without one of these fields")
    role_ids: Optional[List[int]] = Field(default=None, description="Users holding any of these roles: ?role_ids=1&role_ids=2; a tree role assigned at a node that is not archived, or a system role; an archived or unknown role matches nothing. A condition of its own: with the node fields above a user matches both, not the role at that node")
    user_type: Optional[UserType] = Field(default=None, description="Users of this type (GET /user-types)")
    is_active: Optional[bool] = Field(default=None, description="Filter by active status")
    is_online: Optional[bool] = Field(default=None, description="Online now (session touched within the online threshold)")
    created_at_from: Optional[UtcDatetime] = Field(default=None, description="Created after")
    created_at_to: Optional[UtcDatetime] = Field(default=None, description="Created before")
    last_login_from: Optional[UtcDatetime] = Field(default=None, description="Last login after")
    last_login_to: Optional[UtcDatetime] = Field(default=None, description="Last login before")
    last_activity_from: Optional[UtcDatetime] = Field(default=None, description="Last activity (last_activity_at: the latest request of a live session) at or after; users without a live session never match")
    last_activity_to: Optional[UtcDatetime] = Field(default=None, description="Last activity at or before; users without a live session never match")

    # --- Soft Delete ---
    include_deleted: bool = Field(default=False, description="Include archived users (requires user.archive held anywhere; archived users only where user.archive covers them)")
