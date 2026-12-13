from typing import TYPE_CHECKING, Any, Iterable, Optional

from app.backend.enums.errors import AccessErrorCode, RequiredPermissions
from app.backend.enums.general import Permissions
from app.backend.errors.problems import ApiError

if TYPE_CHECKING:
    from app.backend.auth.require import Require


def access_denied(
        code: AccessErrorCode,
        required: Optional["Require"] = None,
        missing: Iterable[str] = (),
        **params: Any,
) -> ApiError:
    """A 403 problem that also says what the route requires and what the caller lacks.

    Usage: raise access_denied(AccessErrorCode.OBSERVATION_NOT_OWNER, required=..., missing=[...])
    """
    return ApiError(
        code,
        required=RequiredPermissions(**required.as_dict()).model_dump() if required is not None else None,
        missing=list(missing),
        **params,
    )


def workspace_access_denied() -> ApiError:
    """The one 403 of a workspace that cannot be opened (X-Workspace, the parent of GET /auth/workspaces): the same
    body for an unknown, an archived, a foreign and an out-of-range node of either kind, so it confirms no existence.
    The fixed pair names both view permissions, never the one of the node's kind."""
    views = sorted(permission.value for permission in (Permissions.POST_VIEW, Permissions.SCOPE_GROUP_VIEW))
    # built here, not through Require (auth.require imports this module): the same body access_denied makes
    return ApiError(AccessErrorCode.WORKSPACE_ACCESS_DENIED, required=RequiredPermissions(any=views).model_dump(),
                    missing=list(views))
