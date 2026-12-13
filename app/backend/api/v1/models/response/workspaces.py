"""Responses of GET /auth/workspaces"""

from typing import List, Literal, Optional

from pydantic import Field

from app.backend.enums.general import ScopeGroupKind
from app.backend.utils.validators import ResponseModel


class WorkspaceResponse(ResponseModel):
    """A node the caller can open as a workspace, with the permissions in effect there (hints for the web: every
    request is still checked by the API)"""
    key: str = Field(description="Scope key: g:<id> or p:<id>; the value of the X-Workspace header")
    kind: Literal["post", "group"]
    id: int
    name: str
    code: Optional[str] = Field(description="Code of a post; null for a group")
    group_kind: Optional[ScopeGroupKind] = Field(description="Kind of a group (group, corps, brigade); null for a post")
    is_archived: bool
    is_home: bool = Field(description="The caller's home post or home group")
    has_children: bool = Field(description="Some child of it can be opened (archived ones only with include_archived)")
    permissions: List[str] = Field(description="Permissions in effect at the node, sorted")


class WorkspaceListResponse(ResponseModel):
    """One page of the children of a node that can be opened"""
    items: List[WorkspaceResponse]
    count_total: int = Field(description="Children that can be opened, before paging")
    page: int
    page_size: int
    switcher: bool = Field(description="The caller has a choice of workspace (a grant at the root, or more than one node of "
                                       "their own): the web decides whether to show a switcher")
