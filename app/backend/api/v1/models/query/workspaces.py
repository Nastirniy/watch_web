"""WorkspaceFilterParams - query of GET /auth/workspaces"""

from typing import Literal, Optional

from pydantic import Field, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.auth.tree.scope import Node
from app.backend.enums.errors import FieldErrorCode
from app.backend.errors.coded import invalid
from app.backend.utils.validators import SecurityValidators

WorkspaceSortField = Literal["name"]


class WorkspaceFilterParams(BaseFilterParams):
    """Which children of one node to list"""

    sort_by: Optional[WorkspaceSortField] = Field(default=None, description="Field to sort by (name, the default)")

    parent: Optional[str] = Field(
        default=None, max_length=64,
        description="Scope key of the node whose children are listed: root, g:<id> or p:<id>. Without it, the top (the "
                    "children of the root). A node that cannot be opened answers 403 workspace_access_denied, one body "
                    "for every reason")
    q: Optional[str] = Field(default=None, max_length=255, description="Name or code contains text")
    kind: Optional[Literal["post", "group"]] = Field(default=None, description="Only posts or only groups")
    include_archived: bool = Field(
        default=False, description="Include archived nodes (listed only where their archive permission is in effect)")

    @field_validator("parent")
    @classmethod
    def parent_is_a_scope_key(cls, value: Optional[str]) -> Optional[str]:
        """exactly root, g:<id> or p:<id> (Node.parse: no leading zeros, no 0, no sign)"""
        if value is None:
            return value
        try:
            Node.parse(value)
        except ValueError as exc:
            raise invalid(FieldErrorCode.WORKSPACE_INVALID) from exc
        return value

    @field_validator("q")
    @classmethod
    def q_text(cls, value: Optional[str]) -> Optional[str]:
        """The free-text rule (single line)"""
        return SecurityValidators.plain_text(value, max_length=255) if value is not None else value
