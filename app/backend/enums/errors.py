"""Problem types of the API (RFC 9457 Problem Details) and field error codes of a 422.

Every error answers Content-Type application/problem+json with
    type      URI of the problem type: <base>/problems/<code>; dereferencing it gives its documentation
    title     fixed summary of the problem type (never changes between occurrences)
    status    HTTP status code of the problem type
    detail    explanation of this occurrence (the title with the params filled in)
    instance  path of the request that failed
    code      the last segment of type: the key of exactly this problem in the web localization package
    <params>  extension members typed below (post_id, offset, ...)

A code names exactly one message, never a category: a new message is a new code. Every problem type
defines its status, title and params here (RFC 9457 section 4), so /problems/<code>, the OpenAPI schemas
and the checks in tests/api/test_error_contract.py all come from this file.

Raise with ApiError(ErrorCode.X, **params) (errors/problems.py), access_denied() for 403, and
invalid(FieldErrorCode.X, **params) inside request model validators (items of a validation_error);
services raise CodedError(ErrorCode.X, **params) (errors/coded.py).
"""
import string
from enum import Enum
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Self

from pydantic import BaseModel, ConfigDict, Field

from app.backend.enums.general import RoleKind, UserType


class RequiredPermissions(BaseModel):
    """Permission requirement of a route, mirrors auth.require.Require"""
    # Every list is in the body, so required in the schema (utils/validators.SERIALIZED_DEFAULTS_REQUIRED; not imported:
    # utils/validators imports this module)
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    all: List[str] = Field(default_factory=list, description="Every permission in this list is required")
    any: List[str] = Field(default_factory=list, description="At least one permission in this list is required")
    at_root: List[str] = Field(
        default_factory=list,
        description="Every permission in this list is required in effect at the root: a tree permission held at the "
                    "root, a system permission through a system role. A grant further down the tree does not count")


class UserRef(BaseModel):
    id: int
    username: str


class PlaceCandidate(BaseModel):
    """A place a typed name could mean (409 place_ambiguous): the client asks the user to pick one and sends its id"""
    id: int
    name: str
    level: str
    path: List[str] = Field(description="Names of the oblast, raion and hromada above the place, from the top")


class ExcessRole(BaseModel):
    id: int
    name: str
    display_name: str


class ExcessScope(BaseModel):
    """The node of an assignment: the root, a scope group or a post"""
    kind: Literal["root", "group", "post"]
    id: Optional[int] = Field(description="Id of the group or the post; null at the root")
    name: str = Field(description="Name of the group or the post; the application name at the root")


class ExcessAssignment(BaseModel):
    """An assignment whose role holds permissions the ceiling of the user's type does not allow"""
    kind: RoleKind = Field(description="The table of the assignment: tree (at a node, /users/{user_id}/assignments) "
                                       "or system (/users/{user_id}/system-assignments); the id is of that table")
    id: int
    role: ExcessRole
    scope: Optional[ExcessScope] = Field(description="The node of the assignment; null when node_visible is false")
    node_visible: bool = Field(description="false: the node lies outside what the caller can see, as in "
                                           "GET /users/{user_id}/assignments, so scope is null")
    excess_permissions: List[str]


class ExcessHolder(BaseModel):
    """A user holding a role whose added permissions the ceiling of the user's type does not allow"""
    id: int
    username: str
    user_type: UserType
    excess_permissions: List[str]


class ProblemSpec(NamedTuple):
    status: int
    title: str
    detail: str
    params: Dict[str, Any]


class FieldSpec(NamedTuple):
    detail: str
    params: Dict[str, Any]


def problem(status: int, title: str, detail: Optional[str] = None, /, **params: object) -> ProblemSpec:
    """status and title of a problem type; detail is a template over params (defaults to the title).
    A param typed Optional[...] may be left out; every other param is required at every raise.
    status, title and detail are positional only: a shared dict of params (`**_ACCESS`) never fills them."""
    return ProblemSpec(status, title, detail or title, params)


def field(detail: str, /, **params: object) -> FieldSpec:
    return FieldSpec(detail, params)


def _text(value: Any) -> Any:
    return ", ".join(map(str, value)) if isinstance(value, (list, tuple)) else value


def placeholders(template: str) -> set:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


class ProblemType(str, Enum):
    """str Enum of problem types: X = ("code", problem(status, title, detail, **params)).
    The title of the type is `problem_title` (`title` would shadow str.title); the body member stays `title`."""

    # Set on each member by __new__ (annotations only: no members)
    status: int
    problem_title: str
    detail_template: str
    params: Dict[str, Any]

    def __new__(cls, value: str, spec: ProblemSpec) -> Self:
        member = str.__new__(cls, value)
        member._value_ = value
        member.status = spec.status
        member.problem_title = spec.title
        member.detail_template = spec.detail
        member.params = spec.params
        return member

    def render(self, params: dict) -> str:
        """detail of an occurrence; lists read as "a, b" """
        return self.detail_template.format(**{k: _text(v) for k, v in params.items()})


class FieldCode(str, Enum):
    """Base of field error codes (items of a validation_error): X = ("code", field(detail, **params))"""

    # Set on each member by __new__ (annotations only: no members)
    detail_template: str
    params: Dict[str, Any]

    def __new__(cls, value: str, spec: FieldSpec) -> Self:
        member = str.__new__(cls, value)
        member._value_ = value
        member.detail_template = spec.detail
        member.params = spec.params
        return member

    def render(self, params: dict) -> str:
        return self.detail_template.format(**{k: _text(v) for k, v in params.items()})


# 403 bodies always say what the route requires and what the caller lacks
_ACCESS = dict(required=Optional[RequiredPermissions], missing=Optional[List[str]])
# 415 bodies always say what the endpoint accepts
_FORMATS = dict(media_type=str, accepted_content_types=List[str], accepted_extensions=List[str])


class AuthErrorCode(ProblemType):
    """401: the frontend tells these apart to decide between a new login and a token refresh."""
    CREDENTIALS_REQUIRED = ("credentials_required", problem(401, "Authentication credentials required"))
    # Also a refresh token sent as bearer: the client contract treats both as "get a new access token"
    INVALID_TOKEN = ("invalid_token", problem(401, "Invalid authentication token"))
    INVALID_REFRESH_TOKEN = ("invalid_refresh_token", problem(401, "Invalid refresh token"))
    # A used refresh token presented again, outside the grace window of the previous one: the session ended
    # (revoke_cause refresh_token_reused); the client logs in again
    REFRESH_TOKEN_REUSED = ("refresh_token_reused", problem(401, "Refresh token used again; the session has ended"))
    CERTIFICATE_VERIFICATION_FAILED = ("certificate_verification_failed", problem(401, "Certificate verification failed"))
    CERTIFICATE_DATA_MISSING = ("certificate_data_missing", problem(401, "Invalid certificate data"))
    CERTIFICATE_NOT_RECOGNIZED = ("certificate_not_recognized", problem(401, "Certificate not recognized"))
    # The certificate is registered but revoked: the person asks for a new one (an expired one is not recognized)
    CERTIFICATE_REVOKED = ("certificate_revoked", problem(401, "Certificate revoked"))
    SESSION_EXPIRED = ("session_expired", problem(401, "Session expired or invalidated"))
    # The session was opened with another client certificate than the one this request presents (RFC 8705)
    TOKEN_CERTIFICATE_MISMATCH = ("token_certificate_mismatch", problem(401, "Token belongs to another client certificate"))
    ACCOUNT_NOT_FOUND = ("account_not_found", problem(401, "Account not found"))
    ACCOUNT_DEACTIVATED = ("account_deactivated", problem(401, "Account deactivated"))
    ACCOUNT_DELETED = ("account_deleted", problem(401, "Account deleted"))


class AccessErrorCode(ProblemType):
    """403: authorization failures, with the required / missing permissions."""
    PERMISSION_DENIED = ("permission_denied", problem(403, "Insufficient permissions", **_ACCESS))
    PERMISSION_REQUIRED_FOR_ACTION = ("permission_required_for_action", problem(
        403, "Permission required for this action", "Permission {permission} is required for {action}",
        permission=str, action=str, **_ACCESS))
    POST_ACCESS_DENIED = ("post_access_denied", problem(
        403, "No access to the data of this post", "Access denied: you can only view {resource_type} data of your assigned posts",
        resource_type=str, post_id=int, **_ACCESS))
    POST_WRITE_DENIED = ("post_write_denied", problem(
        403, "Read-only access to this post", "Access denied: you have read-only access to post {post_id}",
        post_id=int, resource_type=str, **_ACCESS))
    NO_POST_ASSIGNED = ("no_post_assigned", problem(403, "You are not assigned to any post. Please contact an administrator.", **_ACCESS))
    OBSERVATION_NOT_OWNER = ("observation_not_owner", problem(403, "You can only modify your own observations", **_ACCESS))
    MEDIA_NOT_OWNER = ("media_not_owner", problem(403, "You can only archive or restore media files you uploaded", **_ACCESS))
    UPLOAD_SESSION_NOT_OWNER = ("upload_session_not_owner", problem(403, "You can only use upload sessions you opened", **_ACCESS))
    USER_SELF_ONLY = ("user_self_only", problem(403, "You can only view your own account or users of your assigned posts", **_ACCESS))
    # A role assigned at a node (missing: its permissions the caller does not hold there), permissions added to or
    # removed from a role, a role archived or restored (missing: what the caller does not hold anywhere), a post or
    # group moved or restored (missing: what the assignments it puts in effect there give that the caller does not
    # hold at the node, other users' assignments included), a type change (missing: what the new type switches on
    # that the caller does not hold at the assignment's node)
    GRANT_EXCEEDS_OWN_PERMISSIONS = ("grant_exceeds_own_permissions", problem(
        403, "You can only grant or revoke permissions you hold yourself", **_ACCESS))
    # Fields, home post, sessions or archive state of a user the caller's user.* permission does not cover, or who
    # has an assignment the caller could not grant (missing)
    TARGET_USER_MORE_PRIVILEGED = ("target_user_more_privileged", problem(
        403, "This user holds permissions you do not hold", **_ACCESS))
    OBSERVATION_NOT_ACTIVE = ("observation_not_active", problem(
        403, "Observation is no longer active",
        "Cannot archive or restore media of an observation that is no longer active (status: {observation_status})",
        observation_status=str, **_ACCESS))
    # A list filter naming scope entities (post_ids, group_ids, corps_ids, brigade_ids) none of whose ids lies within
    # the caller's rights (foreign, unknown, 0 or negative alike: the body never names the ids, so it confirms no
    # existence). With one id inside, the others are dropped silently and the list answers
    # (AccessControlService.narrow_post_ids / narrow_group_ids).
    FILTER_OUTSIDE_SCOPE = ("filter_outside_scope", problem(
        403, "Nothing this filter names is within your access",
        "None of the ids of {filter_name} is within your access", filter_name=str, **_ACCESS))
    # A workspace (the X-Workspace header, the parent of GET /auth/workspaces) the caller cannot open: unknown, archived
    # without the archive permission, foreign, or outside the caller's rights. ONE body for every reason and kind, no
    # param of its own, required / missing a fixed pair (owner 2026-12-08), so it confirms no existence
    WORKSPACE_ACCESS_DENIED = ("workspace_access_denied", problem(
        403, "This workspace cannot be opened", "This workspace cannot be opened with your permissions", **_ACCESS))
    # In view mode (X-Workspace-Mode: view) a request that is not a read: refused before any handler code, nothing is
    # written. Declared by every route behind require() (the generic 403 of a workspace, GUARDED)
    WORKSPACE_READ_ONLY = ("workspace_read_only", problem(
        403, "This workspace is open for viewing only", "A request that changes data is refused in view mode", **_ACCESS))
    HEALTH_HOST_NOT_ALLOWED = ("health_host_not_allowed", problem(403, "This host is not allowed to access the health endpoint", **_ACCESS))
    # An audit entry that exists outside the nodes where the caller's audit.view_scope is in effect (a system row, a
    # row at the root without the permission held there, a row of another post or group); a missing one is 404
    AUDIT_ENTRY_ACCESS_DENIED = ("audit_entry_access_denied", problem(
        403, "No access to this audit entry",
        "Access denied: audit entry {audit_id} lies outside the nodes whose audit log you may view",
        audit_id=int, **_ACCESS))


class ErrorCode(ProblemType):
    """Every other problem type: 400, 404, 409, 410, 413, 415, 422, 429, 5xx."""

    # ---------------------------------------------------------------- request and framework
    VALIDATION_ERROR = ("validation_error", problem(
        422, "Request validation failed", "The request has {error_count} invalid value(s)",
        error_count=int, errors=List[Dict[str, Any]]))
    ROUTE_NOT_FOUND = ("route_not_found", problem(404, "Route not found"))
    # No params: the page answers for any path segment, which is never echoed back
    PROBLEM_TYPE_NOT_FOUND = ("problem_type_not_found", problem(404, "Problem type not found"))
    METHOD_NOT_ALLOWED = ("method_not_allowed", problem(405, "Method not allowed"))
    BODY_PARSE_ERROR = ("body_parse_error", problem(400, "The request body could not be parsed"))
    INTERNAL_ERROR = ("internal_error", problem(
        500, "Internal server error", "Internal server error; quote {error_id} when reporting it", error_id=str))
    # GET /health/ready: this process must not take requests now (reason_code database_unreachable or
    # schema_out_of_range, RELEASE.md); Retry-After 10
    SERVICE_NOT_READY = ("service_not_ready", problem(
        503, "Service not ready", "This process is not ready to take requests: {reason_code}", reason_code=str))
    # No free connection of the request pool within database.pool_timeout_seconds (an overload): any route, with
    # Retry-After; the client backs off and repeats, nothing was done
    DATABASE_BUSY = ("database_busy", problem(
        503, "Database busy", "The server has no free database connection now; try again after Retry-After"))
    # A deadlock (MariaDB / MySQL 1213): InnoDB rolled the request's transaction back, an expected outcome of
    # concurrent writes and no defect: any route, with Retry-After; the client repeats the request
    DATABASE_CONFLICT = ("database_conflict", problem(
        503, "Database write conflict",
        "The change met another change made at the same moment and was not stored; try again after Retry-After"))
    DATA_TOO_LONG = ("data_too_long", problem(422, "Data too long for one or more fields"))
    FORM_CONTENT_TYPE_REQUIRED = ("form_content_type_required", problem(
        415, "Form fields required",
        # content_type: the type sent, left out when it could not be parsed (a header is never echoed as sent)
        "Send the fields as multipart/form-data or application/x-www-form-urlencoded", content_type=Optional[str]))
    HEALTH_RATE_LIMITED = ("health_rate_limited", problem(
        429, "Rate limit exceeded", "Rate limit exceeded: at most {max_requests} requests per {window_seconds} seconds",
        max_requests=int, window_seconds=int))

    # ---------------------------------------------------------------- auth and sessions
    LOGIN_DATA_REQUIRED = ("login_data_required", problem(400, "JSON authentication data required in development mode"))
    SESSION_NOT_FOUND = ("session_not_found", problem(404, "Session not found"))
    SESSION_ALREADY_ENDED = ("session_already_ended", problem(409, "Session already ended", end_reason=Optional[str]))
    SESSION_ALREADY_INVALIDATED = ("session_already_invalidated", problem(400, "Session already invalidated"))

    # ---------------------------------------------------------------- users
    USER_NOT_FOUND = ("user_not_found", problem(404, "User not found"))
    USER_NOT_ARCHIVED = ("user_not_archived", problem(409, "User is not archived"))
    USERNAME_TAKEN = ("username_taken", problem(400, "User with this username already exists"))
    USERNAME_OR_CERTIFICATE_TAKEN = ("username_or_certificate_taken", problem(400, "User with this username or certificate already exists"))
    CERTIFICATE_TAKEN = ("certificate_taken", problem(400, "Certificate already registered"))
    CERTIFICATE_FILE_EMPTY = ("certificate_file_empty", problem(400, "Certificate file is empty"))
    CERTIFICATE_FILE_TOO_LARGE = ("certificate_file_too_large", problem(
        413, "Certificate file is too large", "Certificate file is too large (at most {max_bytes} bytes)", max_bytes=int))
    CERTIFICATE_INVALID = ("certificate_invalid", problem(400, "Invalid certificate"))
    CERTIFICATE_AUTHORITY_NOT_CONFIGURED = ("certificate_authority_not_configured", problem(
        503, "Certificate authority not configured"))
    # The signing service (pki-signer) did not answer: nothing was issued, the request may be repeated
    CERTIFICATE_AUTHORITY_UNAVAILABLE = ("certificate_authority_unavailable", problem(
        503, "Certificate authority unavailable"))
    # No such certificate for the user of the path (also the id of another user's certificate)
    CERTIFICATE_NOT_FOUND = ("certificate_not_found", problem(404, "Certificate not found"))
    # Export of a revoked or expired certificate
    CERTIFICATE_NOT_ACTIVE = ("certificate_not_active", problem(409, "Certificate is not active"))
    # Revoking a certificate that is revoked already (revoking is final)
    CERTIFICATE_ALREADY_REVOKED = ("certificate_already_revoked", problem(409, "Certificate already revoked"))
    # Export of a certificate the API did not issue (uploaded, legacy, configured): there is no package
    CERTIFICATE_NOT_EXPORTABLE = ("certificate_not_exportable", problem(409, "Certificate has no stored package"))
    # The folder of an issued certificate was removed by hand
    CERTIFICATE_FILES_MISSING = ("certificate_files_missing", problem(410, "Certificate files missing"))
    CANNOT_DEACTIVATE_SELF = ("cannot_deactivate_self", problem(400, "You cannot deactivate your own account"))
    CANNOT_ARCHIVE_SELF = ("cannot_archive_self", problem(400, "You cannot archive your own account"))

    # ---------------------------------------------------------------- roles and permissions
    ROLE_NOT_FOUND = ("role_not_found", problem(404, "Role not found", role_id=Optional[int]))
    ROLE_NOT_ARCHIVED = ("role_not_archived", problem(409, "Role is not archived"))
    ROLE_NAME_TAKEN = ("role_name_taken", problem(400, "Role with this name already exists"))
    ROLE_NAME_ARCHIVED = ("role_name_archived", problem(
        409, "Role name belongs to an archived role",
        "Role with this name exists as an archived role ({role_id}); restore it or choose another name", role_id=int))
    BUILTIN_ROLE_NOT_ARCHIVABLE = ("builtin_role_not_archivable", problem(409, "Built-in roles cannot be archived"))
    BUILTIN_ROLE_NOT_DELETABLE = ("builtin_role_not_deletable", problem(409, "Built-in roles cannot be deleted"))
    BUILTIN_ROLE_NOT_RENAMABLE = ("builtin_role_not_renamable", problem(409, "Built-in roles cannot be renamed"))
    # Seeding restores the permissions of every built-in role at start; the API never changes their set (clone it)
    BUILTIN_ROLE_PERMISSIONS_FIXED = ("builtin_role_permissions_fixed", problem(
        409, "The permissions of built-in roles cannot be changed"))
    LAST_ADMIN_REQUIRED = ("last_admin_required", problem(409, "This change would leave no effective administrator"))
    CANNOT_REMOVE_OWN_ADMIN = ("cannot_remove_own_admin", problem(409, "You cannot remove administrator access from yourself"))
    ROLE_DELETE_REQUIRES_ARCHIVE = ("role_delete_requires_archive", problem(409, "Role must be archived before it can be deleted permanently"))
    ROLE_HAS_ACTIVE_USERS = ("role_has_active_users", problem(
        409, "Role is still assigned to active users; unassign it before deleting permanently", assigned_users=List[UserRef]))
    ROLE_PERMISSION_NOT_ASSIGNED = ("role_permission_not_assigned", problem(404, "Permission is not assigned to this role"))
    PERMISSION_NOT_FOUND = ("permission_not_found", problem(404, "Permission not found"))

    # ---------------------------------------------------------------- role assignments
    ASSIGNMENT_NOT_FOUND = ("assignment_not_found", problem(404, "Role assignment not found"))
    ASSIGNMENT_EXISTS = ("assignment_exists", problem(409, "The user already holds this role at this scope"))
    # Every user keeps at least one assignment (spec section 6 rule 6)
    LAST_ASSIGNMENT_REQUIRED = ("last_assignment_required", problem(
        409, "The last role assignment of a user cannot be removed"))
    # A system role is assigned without a node (system assignments), a tree role at a node (authorization v3)
    ROLE_IS_SYSTEM = ("role_is_system", problem(
        409, "A system role is given as a system assignment",
        "Role {role_id} is a system role: use the system assignments of the user", role_id=int))
    ROLE_IS_TREE = ("role_is_tree", problem(
        409, "A tree role is given at a node",
        "Role {role_id} is a tree role: use the assignments of the user", role_id=int))
    # A role holds permissions of one level: the level of its kind (authorization v3)
    PERMISSION_LEVEL_MISMATCH = ("permission_level_mismatch", problem(
        409, "A role holds permissions of its own level only",
        "A {role_kind} role cannot hold: {permissions}",
        role_kind=RoleKind, permissions=List[str]))
    # Every role a user holds fits the ceiling of the user's type (spec section 4)
    ROLE_EXCEEDS_USER_TYPE = ("role_exceeds_user_type", problem(
        409, "The role holds permissions the user's type does not allow",
        "A user of type {user_type} cannot hold: {excess_permissions}",
        user_type=UserType, excess_permissions=List[str]))
    # A type change keeps every other assignment: each must fit the ceiling of the new type (spec section 4)
    USER_TYPE_CEILING_EXCEEDED = ("user_type_ceiling_exceeded", problem(
        409, "Assignments of the user exceed the ceiling of the new type",
        "A user of type {user_type} cannot hold the roles of the listed assignments: remove them first",
        user_type=UserType, assignments=List[ExcessAssignment]))
    # Permissions added to a role reach every holder of the role: each holder's type must allow them
    ROLE_HOLDERS_EXCEED_USER_TYPE = ("role_holders_exceed_user_type", problem(
        409, "The type of a user holding this role does not allow the added permissions",
        users=List[ExcessHolder]))

    # ---------------------------------------------------------------- posts
    POST_NOT_FOUND = ("post_not_found", problem(404, "Post not found", post_id=Optional[int]))
    POST_CODE_TAKEN = ("post_code_taken", problem(400, "Post with this code already exists"))
    POST_NOT_ARCHIVED = ("post_not_archived", problem(409, "Post is not archived"))
    # The data of an archived post is read-only history; it cannot become a home post either
    POST_ARCHIVED = ("post_archived", problem(
        409, "Post is archived", "Post {post_id} is archived: its data is read-only", post_id=int))

    # ---------------------------------------------------------------- scope groups
    SCOPE_GROUP_NOT_FOUND = ("scope_group_not_found", problem(404, "Scope group not found"))
    SCOPE_GROUP_NOT_ARCHIVED = ("scope_group_not_archived", problem(409, "Scope group is not archived"))
    # An archived group (a corps, a brigade, a plain group) cannot become the home node of a user
    SCOPE_GROUP_ARCHIVED = ("scope_group_archived", problem(
        409, "Scope group is archived", "Scope group {group_id} is archived: it cannot become a home", group_id=int))
    SCOPE_GROUP_NOT_EMPTY = ("scope_group_not_empty", problem(
        409, "Scope group is not empty", "Scope group has active groups or posts: move or archive them first"))
    SCOPE_GROUP_CYCLE = ("scope_group_cycle", problem(
        409, "Scope group cannot move into its own subtree", "A group cannot become a child of itself or of its descendant"))
    SCOPE_GROUP_DEPTH_EXCEEDED = ("scope_group_depth_exceeded", problem(
        409, "Scope group tree is too deep", "Groups can be nested at most {max_depth} levels deep", max_depth=int))
    SCOPE_GROUP_NAME_TAKEN = ("scope_group_name_taken", problem(
        409, "Scope group name already exists", "A group with this name already exists under the same parent"))
    SCOPE_GROUP_PARENT_NOT_ALLOWED = ("scope_group_parent_not_allowed", problem(
        409, "Scope group cannot sit there", "A {group_kind} cannot sit in a {parent_kind}",
        group_kind=str, parent_kind=str))
    CORPS_HAS_BRIGADES = ("corps_has_brigades", problem(
        409, "Corps has active brigades", "Move or archive its brigades first, or archive with cascade"))

    # ---------------------------------------------------------------- queued moves
    MOVE_NOT_FOUND = ("move_not_found", problem(404, "Move not found"))
    MOVE_NOT_WAITING = ("move_not_waiting", problem(
        409, "Move is no longer waiting", "The move is {move_status}: only a waiting move can be cancelled",
        move_status=str))
    # A new upload below a waiting move, or a move whose subtree overlaps a waiting one (Retry-After)
    MOVE_PENDING = ("move_pending", problem(
        409, "A move is waiting here", "Move {move_id} is waiting for the uploads below it; try again later",
        move_id=int))
    # The request that moves says where it thinks the node is: missing or not where it is. Stale forms and two
    # administrators at once never overwrite each other. current_place: MovePlace; the id only of a group the caller sees
    MOVE_CONFLICT = ("move_conflict", problem(
        409, "The node is not where this request expected", "Read the record again and decide; nothing moved",
        current_place=str, current_group_id=Optional[int]))
    # A request that would have to wait may hold nothing but the move: a waiting operation never holds half an update
    MOVE_NOT_ALONE = ("move_not_alone", problem(
        422, "A move that has to wait must be its own request",
        "Uploads hold this move, and the request also changes: {changed_fields}. Send the move on its own",
        changed_fields=List[str]))

    # ---------------------------------------------------------------- events
    # This worker holds events.max_streams_per_worker streams, or it is stopping (Retry-After)
    EVENT_STREAM_CAPACITY = ("event_stream_capacity", problem(
        503, "Event stream unavailable", "This server cannot open another event stream now; try again later"))

    # ---------------------------------------------------------------- dictionaries
    CATEGORY_NOT_FOUND = ("category_not_found", problem(404, "Category not found", category_id=Optional[int]))
    CATEGORY_NOT_ARCHIVED = ("category_not_archived", problem(409, "Category is not archived"))
    CATEGORY_NAME_TAKEN = ("category_name_taken", problem(
        400, "Category name already exists", "Category with name '{name}' already exists", name=str))
    CATEGORY_HAS_SIGNAL_TYPES = ("category_has_signal_types", problem(
        409, "Cannot archive a category that has signal types"))
    CATEGORY_NAME_ARCHIVED = ("category_name_archived", problem(
        400, "Category name belongs to an archived category", "Category with name '{name}' already exists as an archived category", name=str))
    TAG_NOT_FOUND = ("tag_not_found", problem(404, "Tag not found"))
    TAGS_NOT_FOUND = ("tags_not_found", problem(404, "Tags not found", "Tags not found: {tag_ids}", tag_ids=List[int]))
    TAG_NOT_ARCHIVED = ("tag_not_archived", problem(409, "Tag is not archived"))
    TAG_NAME_TAKEN = ("tag_name_taken", problem(400, "Tag name already exists", "Tag with name '{name}' already exists", name=str))
    TAG_NAME_ARCHIVED = ("tag_name_archived", problem(
        400, "Tag name belongs to an archived tag", "Tag with name '{name}' already exists as an archived tag", name=str))
    SIGNAL_TYPE_NOT_FOUND = ("signal_type_not_found", problem(404, "Signal type not found", signal_type_id=Optional[int]))
    SIGNAL_TYPE_NOT_ARCHIVED = ("signal_type_not_archived", problem(409, "Signal type is not archived"))
    SIGNAL_TYPE_CODE_TAKEN = ("signal_type_code_taken", problem(
        400, "Signal type code already exists", "Signal type with code '{signal_type_code}' already exists", signal_type_code=str))
    SIGNAL_TYPE_CODE_ARCHIVED = ("signal_type_code_archived", problem(
        400, "Signal type code belongs to an archived signal type",
        "Signal type with code '{signal_type_code}' already exists as an archived signal type", signal_type_code=str))
    SIGNAL_TYPE_INACTIVE = ("signal_type_inactive", problem(
        400, "Signal type is inactive", "Signal type '{signal_type_name}' is inactive and cannot be used", signal_type_name=str))
    SIGNAL_TYPE_CATEGORY_ARCHIVED = ("signal_type_category_archived", problem(
        409, "The category of the signal type is archived"))
    SIGNAL_TYPE_HAS_OBSERVATIONS = ("signal_type_has_observations", problem(400, "Cannot archive a signal type that has observations"))

    # ---------------------------------------------------------------- observations and frequencies
    OBSERVATION_NOT_FOUND = ("observation_not_found", problem(404, "Observation not found"))
    OBSERVATION_SIGNAL_TYPE_ARCHIVED = ("observation_signal_type_archived", problem(
        409, "The signal type of the observation is archived"))
    REPORT_TOO_LARGE = ("report_too_large", problem(
        422, "Report too large", "The report has more than {max_rows} rows; narrow the filters", max_rows=int))
    OBSERVATION_NOT_ARCHIVED = ("observation_not_archived", problem(409, "Observation is not archived"))
    FREQUENCY_NOT_FOUND = ("frequency_not_found", problem(404, "Frequency not found"))
    FREQUENCY_NOT_ARCHIVED = ("frequency_not_archived", problem(409, "Frequency is not archived"))
    LAST_FREQUENCY_NOT_ARCHIVABLE = ("last_frequency_not_archivable", problem(409, "The last active frequency of an observation cannot be archived"))
    # An Idempotency-Key the caller already used for this operation with another request (services/idempotency.py)
    IDEMPOTENCY_KEY_REUSED = ("idempotency_key_reused", problem(
        422, "Idempotency key already used", "This Idempotency-Key was used with another request; send a new key"))

    # ---------------------------------------------------------------- statistics
    PERIOD_REVERSED = ("period_reversed", problem(
        400, "Period start is after its end", "{fields}: start must not be after end", fields=str))
    PERIOD_TOO_LONG = ("period_too_long", problem(
        400, "Period too long", "Period longer than {max_days} days for group_by={group_by}", max_days=int, group_by=str))
    STATS_PERIOD_OUT_OF_RANGE = ("stats_period_out_of_range", problem(
        422, "Period too close to the limits of the calendar",
        "The period, with its default start and its buckets in the time zone, must lie inside the years 1 to 9999"))
    UNKNOWN_TIME_ZONE = ("unknown_time_zone", problem(400, "Unknown time zone", "Unknown time zone: {time_zone}", time_zone=str))

    # ---------------------------------------------------------------- database backups (status only)
    # backup.dir is not set: the server makes no backups this API knows of
    BACKUPS_NOT_CONFIGURED = ("backups_not_configured", problem(503, "Backups not configured"))
    # backup.dir is set but cannot be read (share not mounted, permissions); the path is in the log only
    BACKUP_DIRECTORY_UNAVAILABLE = ("backup_directory_unavailable", problem(503, "Backup directory unavailable"))

    # ---------------------------------------------------------------- audit log
    AUDIT_ENTRY_NOT_FOUND = ("audit_entry_not_found", problem(
        404, "Audit entry not found", "Audit entry {audit_id} not found", audit_id=int))
    # PATCH /audit-logs/settings: the category audit is the record of the log itself (settings, purges, exports,
    # database restores) and is always written
    AUDIT_CATEGORY_NOT_SWITCHABLE = ("audit_category_not_switchable", problem(
        422, "This audit category cannot be switched off",
        "The audit category {category_name} cannot be switched off", category_name=str))
    # A retention_days below audit.min_purge_age_days (PATCH /audit-logs/settings); the audit-purge tool refuses a
    # purge of younger rows with the same code
    AUDIT_PURGE_TOO_RECENT = ("audit_purge_too_recent", problem(
        422, "Audit rows are kept longer than that",
        "Audit rows of the category {category_name} are kept at least {min_days} days", category_name=str,
        min_days=int))

    # ---------------------------------------------------------------- media files
    MEDIA_NOT_FOUND = ("media_not_found", problem(404, "Media file not found"))
    MEDIA_NOT_ARCHIVED = ("media_not_archived", problem(409, "Media file is not archived"))
    MEDIA_OBSERVATION_NOT_FOUND = ("media_observation_not_found", problem(404, "Associated observation not found"))
    MEDIA_FILE_MISSING = ("media_file_missing", problem(404, "File is missing on disk"))
    RANGE_NOT_SATISFIABLE = ("range_not_satisfiable", problem(
        416, "Range not satisfiable", "No byte of the requested range exists in the file of {size_bytes} bytes",
        size_bytes=int))
    MEDIA_PATH_UNRESOLVED = ("media_path_unresolved", problem(500, "Cannot resolve file path relative to storage root"))
    MEDIA_TYPE_UNKNOWN = ("media_type_unknown", problem(415, "Unknown media type", "Unknown media type '{media_type}'", **_FORMATS))
    MEDIA_EXTENSION_NOT_ACCEPTED = ("media_extension_not_accepted", problem(
        415, "File extension not accepted", "File extension '{extension}' is not accepted for {media_type}",
        extension=str, **_FORMATS))
    MEDIA_EXTENSION_DANGEROUS = ("media_extension_dangerous", problem(
        415, "File extension not allowed", "File extension '{extension}' is not allowed", extension=str, **_FORMATS))
    MEDIA_CONTENT_TYPE_NOT_ACCEPTED = ("media_content_type_not_accepted", problem(
        # content_type: the declared or detected type, left out when a declared one could not be parsed
        415, "Content type not accepted", "The content type is not accepted for {media_type}",
        content_type=Optional[str], **_FORMATS))
    MEDIA_CONTENT_TYPE_EXTENSION_MISMATCH = ("media_content_type_extension_mismatch", problem(
        415, "Content-Type does not match the file extension",
        "Content-Type '{content_type}' does not match the file extension (expected {expected_content_type})",
        content_type=str, expected_content_type=str, **_FORMATS))
    # A text/* format (Markdown, plain text, CSV) is stored only as UTF-8 without NUL bytes; content_type is the format's
    DOCUMENT_TEXT_INVALID = ("document_text_invalid", problem(
        415, "Document text is not valid UTF-8",
        "A {content_type} file must be UTF-8 text without NUL bytes", content_type=str, **_FORMATS))
    MEDIA_FILE_TOO_LARGE = ("media_file_too_large", problem(
        413, "File too large for its format", "File exceeds the {max_file_size_bytes} byte limit for {content_type}",
        content_type=str, max_file_size_bytes=int, file_size_bytes=Optional[int]))
    MEDIA_FILE_EMPTY = ("media_file_empty", problem(400, "File is empty"))
    MEDIA_UPLOADS_BUSY = ("media_uploads_busy", problem(503, "Too many concurrent uploads, try again later"))
    MEDIA_UPLOAD_SOURCE_MISSING = ("media_upload_source_missing", problem(400, "Uploaded file not found"))
    MEDIA_STORE_FAILED = ("media_store_failed", problem(500, "Failed to store the file"))
    NGINX_UPLOAD_DISABLED = ("nginx_upload_disabled", problem(501, "Nginx upload offloading is not enabled"))
    NGINX_FILE_NAME_MISSING = ("nginx_file_name_missing", problem(400, "Missing X-File-Name header"))
    NGINX_FILE_NAME_INVALID = ("nginx_file_name_invalid", problem(400, "X-File-Name is not a file in the upload temp directory"))
    THUMBNAILS_UNSUPPORTED = ("thumbnails_unsupported", problem(422, "Thumbnails are not supported for this media type"))
    IMAGE_TOO_LARGE_FOR_THUMBNAILS = ("image_too_large_for_thumbnails", problem(
        422, "Image too large for thumbnails",
        "The image has {megapixels} megapixels; thumbnails are rendered for images of at most {max_megapixels}",
        megapixels=float, max_megapixels=float))
    NO_VIDEO_STREAM = ("no_video_stream", problem(422, "The file has no video stream"))
    POSTER_FAILED = ("poster_failed", problem(
        409, "Poster extraction failed; a holder of media.update can regenerate it", thumbnail_status=str, attempts=int))
    STORYBOARD_FAILED = ("storyboard_failed", problem(409, "Storyboard generation failed", attempts=int))
    STORYBOARD_UNSUPPORTED = ("storyboard_unsupported", problem(
        422, "No storyboard for this media",
        "Storyboards exist for videos of at least {min_duration_seconds} s while they are turned on",
        min_duration_seconds=int))
    THUMBNAIL_RENDERER_ERROR = ("thumbnail_renderer_error", problem(502, "Thumbnail renderer returned an error"))
    THUMBNAIL_RENDERER_UNAVAILABLE = ("thumbnail_renderer_unavailable", problem(503, "Thumbnail renderer unavailable"))

    # ---------------------------------------------------------------- media formats (administration)
    MEDIA_FORMAT_NOT_FOUND = ("media_format_not_found", problem(404, "Media format not found"))
    MEDIA_FORMAT_NOT_ARCHIVED = ("media_format_not_archived", problem(409, "Media format is not archived"))
    MEDIA_FORMAT_EXISTS = ("media_format_exists", problem(
        400, "Media format already exists", "Media format '{content_type}' already exists ({format_id})",
        content_type=str, format_id=int))
    MEDIA_FORMAT_NO_FIELDS = ("media_format_no_fields", problem(400, "No fields to update"))
    MEDIA_FORMAT_SIZE_ABOVE_CEILING = ("media_format_size_above_ceiling", problem(
        400, "Size limit above the server ceiling",
        "max_file_size_bytes {max_file_size_bytes} exceeds the server ceiling of {ceiling_bytes} bytes",
        max_file_size_bytes=int, ceiling_bytes=int))
    MEDIA_FORMAT_CONTENT_TYPE_MISMATCH = ("media_format_content_type_mismatch", problem(
        400, "content_type does not belong to media_type",
        "content_type '{content_type}' must belong to the families of media type {media_type} (put other spellings into aliases)",
        content_type=str, media_type=str))
    MEDIA_FORMAT_EXTENSION_CLASH = ("media_format_extension_clash", problem(
        400, "Extension belongs to another format",
        "Extension(s) {extensions} already belong to format '{format_content_type}' ({format_id})",
        extensions=List[str], format_content_type=str, format_id=int))
    MEDIA_FORMAT_CONTENT_TYPE_CLASH = ("media_format_content_type_clash", problem(
        400, "Content-Type belongs to another format",
        "Content-Type(s) {content_types} already belong to format '{format_content_type}' ({format_id})",
        content_types=List[str], format_content_type=str, format_id=int))

    # ---------------------------------------------------------------- user guides
    GUIDE_NOT_FOUND = ("guide_not_found", problem(404, "User guide not found", guide_id=int))
    GUIDE_NOT_ARCHIVED = ("guide_not_archived", problem(409, "User guide is not archived"))
    # A file of the guide in the path: unknown, of another guide, archived (without include_deleted), or gone from disk
    # (file_id absent then: stored_file_response's missing= carries no params)
    GUIDE_FILE_NOT_FOUND = ("guide_file_not_found", problem(404, "User guide file not found", file_id=Optional[int]))
    GUIDE_FILE_NOT_ARCHIVED = ("guide_file_not_archived", problem(409, "User guide file is not archived"))

    # ---------------------------------------------------------------- places
    PLACE_NOT_FOUND = ("place_not_found", problem(404, "Place not found", place_id=Optional[int]))
    PLACE_ARCHIVED = ("place_archived", problem(
        409, "Place is archived", "Place {place_id} is archived: it cannot be chosen for new data", place_id=int))
    PLACE_NOT_ARCHIVED = ("place_not_archived", problem(409, "Place is not archived"))
    # Several places carry the name typed (place_text): the client picks one and sends place_id
    PLACE_AMBIGUOUS = ("place_ambiguous", problem(
        409, "Several places have this name",
        "Several places match the name; pick one and send its place_id", candidates=List[PlaceCandidate]))
    # A place of the codifier is owned by the editions loaded from the ministry's file: it is never edited by hand
    PLACE_FROM_CODIFIER = ("place_from_codifier", problem(
        409, "Place comes from the codifier", "Places of the official codifier change only with a new edition"))
    PLACE_NAME_TAKEN = ("place_name_taken", problem(
        409, "A place with this name already exists", "A place with this name already exists under the parent",
        place_id=Optional[int]))
    PLACE_MERGE_TARGET = ("place_merge_target", problem(
        409, "Cannot merge into this place", "A place is merged into another, live place, never into itself"))

    # ---------------------------------------------------------------- resumable uploads
    UPLOAD_SESSION_NOT_FOUND = ("upload_session_not_found", problem(404, "Upload session not found"))
    UPLOAD_SESSION_CLOSED = ("upload_session_closed", problem(
        410, "Upload session is closed", "Upload session is {session_status}; open a new session",
        session_status=str, media_file_id=Optional[int]))
    UPLOAD_SESSION_COMPLETED = ("upload_session_completed", problem(409, "Session is completed; archive the media file instead"))
    # Another complete is storing the file (status completing): no chunk, abort or second complete meanwhile
    UPLOAD_SESSION_COMPLETING = ("upload_session_completing", problem(409, "Session is being completed; ask GET for its status"))
    UPLOAD_OFFSET_REQUIRED = ("upload_offset_required", problem(400, "Upload-Offset header is required and must be a non-negative integer"))
    UPLOAD_OFFSET_MISMATCH = ("upload_offset_mismatch", problem(
        409, "Upload-Offset does not match the session offset",
        "Upload-Offset {sent_offset} does not match the session offset {offset}; continue from the offset in the Upload-Offset header",
        offset=int, sent_offset=int))
    UPLOAD_CHUNK_CONTENT_TYPE = ("upload_chunk_content_type", problem(415, "Send chunks as application/offset+octet-stream"))
    UPLOAD_CHUNK_EMPTY = ("upload_chunk_empty", problem(400, "Empty chunk"))
    UPLOAD_CHUNK_TOO_LARGE = ("upload_chunk_too_large", problem(
        413, "Chunk too large", "Chunk exceeds max_chunk_bytes ({max_chunk_bytes})", max_chunk_bytes=int, offset=int))
    UPLOAD_CHUNK_OVERRUN = ("upload_chunk_overrun", problem(
        413, "Chunk overruns the declared expected_size", expected_size=int, offset=int))
    UPLOAD_WRITER_BUSY = ("upload_writer_busy", problem(
        409, "Another chunk is being written to this session; retry after it finishes", offset=int))
    UPLOAD_CHUNK_NOT_STORED = ("upload_chunk_not_stored", problem(
        400, "Chunk was not stored; ask GET for the current offset and resend", offset=int))
    UPLOAD_INCOMPLETE = ("upload_incomplete", problem(
        409, "Upload incomplete", "{missing_bytes} byte(s) still missing; continue sending chunks from offset {offset}",
        missing_bytes=int, offset=int, expected_size=int))
    UPLOAD_BYTES_MISSING = ("upload_bytes_missing", problem(410, "Stored bytes are missing; open a new session", session_status=str))
    UPLOAD_CHECKSUM_MISMATCH = ("upload_checksum_mismatch", problem(
        422, "sha256 of the received bytes does not match; the session is aborted, open a new one",
        expected_sha256=str, actual_sha256=str))


class FieldErrorCode(FieldCode):
    """Rules of the API on single values. Built-in checks keep pydantic's codes (missing, string_too_short, ...)."""
    WORKSPACE_INVALID = ("workspace_invalid", field("Not a workspace key: root, g:<id> or p:<id>, ids from 1 without leading zeros"))
    WORKSPACE_MODE_INVALID = ("workspace_mode_invalid", field("Not a workspace mode: work or view"))
    WORKSPACE_REQUIRED = ("workspace_required", field("The view mode needs a workspace: send X-Workspace too"))
    VALUE_EMPTY = ("value_empty", field("Value cannot be empty"))
    VALUE_NULL = ("value_null", field("Value cannot be null, omit the field to keep the current value"))
    VALUE_NOT_STRING = ("value_not_string", field("Input must be a string"))
    STRING_TOO_LONG = ("string_too_long", field("String should have at most {max_length} characters", max_length=int))
    TEXT_SCRIPT_PATTERN = ("text_script_pattern", field("Text contains a forbidden script pattern"))
    TEXT_CONTROL_CHARACTER = ("text_control_character", field("Text contains a control character"))
    LANGUAGE_TAG_INVALID = ("language_tag_invalid", field(
        "Not a language tag: 2 or 3 letters, then subtags of letters or digits joined by hyphens (uk, en-US)"))
    USERNAME_INVALID = ("username_invalid", field("Username must be 3-50 characters: letters, digits and . _ -"))
    USERNAME_RESERVED = ("username_reserved", field("Username is reserved"))
    EMAIL_INVALID = ("email_invalid", field("Invalid email format"))
    IP_ADDRESS_INVALID = ("ip_address_invalid", field("Invalid IP address format"))
    FILENAME_INVALID = ("filename_invalid", field("Invalid filename: only letters, digits, dots, dashes and underscores are allowed"))
    FILENAME_TRAVERSAL = ("filename_traversal", field("Path traversal detected in filename"))
    FILENAME_TOO_LONG = ("filename_too_long", field("Filename too long"))
    INTEGER_REQUIRED = ("integer_required", field("Value must be an integer"))
    VALUE_TOO_SMALL = ("value_too_small", field("Value must be at least {min_value}", min_value=float))
    VALUE_TOO_LARGE = ("value_too_large", field("Value must be at most {max_value}", max_value=float))
    COORDINATES_NOT_NUMERIC = ("coordinates_not_numeric", field("Coordinates must be numeric"))
    LATITUDE_OUT_OF_RANGE = ("latitude_out_of_range", field("Latitude must be between -90 and 90"))
    LONGITUDE_OUT_OF_RANGE = ("longitude_out_of_range", field("Longitude must be between -180 and 180"))
    PERMISSION_IDS_DUPLICATE = ("permission_ids_duplicate", field("Duplicate permission IDs are not allowed"))
    AUDIT_CATEGORIES_DUPLICATE = ("audit_categories_duplicate", field("Each audit category may be given once"))
    PERMISSIONS_UNKNOWN = ("permissions_unknown", field("Unknown permissions: {permissions}", permissions=List[str]))
    SCOPE_ID_REQUIRED = ("scope_id_required", field("A group or post scope needs the id of the group or post"))
    SCOPE_ID_NOT_ALLOWED = ("scope_id_not_allowed", field("The root scope has no id"))
    HOME_NODE_CONFLICT = ("home_node_conflict", field("Give post_id or home_group_id, not both"))
    CERTIFICATE_CN_INVALID = ("certificate_cn_invalid", field("Invalid certificate CN format"))
    CERTIFICATE_SERIAL_INVALID = ("certificate_serial_invalid", field("Invalid certificate serial format"))
    CERTIFICATE_FINGERPRINT_INVALID = ("certificate_fingerprint_invalid", field("Invalid certificate fingerprint format"))
    CERTIFICATE_LABEL_INVALID = ("certificate_label_invalid", field(
        "Certificate label must be 1 to 64 characters without control characters"))
    # The limit is a setting (settings.pki.max_validity_days), so a code of its own instead of pydantic's static le
    VALIDITY_DAYS_TOO_LONG = ("validity_days_too_long", field("Validity is at most {max_days} days", max_days=int))
    SEARCH_LOGIC_INVALID = ("search_logic_invalid", field("logic must be 'and' or 'or'"))
    CONTENT_TYPE_INVALID = ("content_type_invalid", field("Not a valid Content-Type (expected type/subtype, lower case)"))
    EXTENSION_INVALID = ("extension_invalid", field("Not a valid extension (expected .ext, letters and digits, up to 10 characters)"))
    EXTENSIONS_REQUIRED = ("extensions_required", field("At least one extension is required"))
    MEDIA_TYPE_NOT_ACCEPTED = ("media_type_not_accepted", field("media_type must be one of {accepted}", accepted=List[str]))
    CONTENT_TYPE_OUTSIDE_MEDIA_TYPE = ("content_type_outside_media_type", field(
        "content_type must belong to the families of media type {media_type} (put other spellings into aliases)", media_type=str))
    CONTENT_TYPE_FORBIDDEN = ("content_type_forbidden", field(
        "Content-Type '{content_type}' is never accepted: it runs code when opened", content_type=str))
    CONTENT_TYPE_OPAQUE = ("content_type_opaque", field(
        "Content-Type '{content_type}' names no format: octet-stream is what the sniffer answers for unknown bytes",
        content_type=str))
    CONFIDENCE_LEVEL_INVALID = ("confidence_level_invalid", field("confidence_level must be one of: {accepted}", accepted=List[str]))
    PAGINATION_NEGATIVE = ("pagination_negative", field("Pagination values must be non-negative"))
    DATE_FILTERS_CONFLICT = ("date_filters_conflict", field(
        "Cannot use last_n_days together with observed_at_from or observed_at_to"))
    REPORT_KIND_CONFLICT = ("report_kind_conflict", field(
        "frequency_kind differs from the band kind of the report type (rc_freq_part, rc_freq_grouped: rc; "
        "video_freq_part, video_freq_grouped: video)"))
    RELATIVE_DATE_FILTERS_CONFLICT = ("relative_date_filters_conflict", field("Cannot use both last_n_days and day_offset"))
    OBSERVED_AT_RANGE_REVERSED = ("observed_at_range_reversed", field("observed_at_from must be before or equal to observed_at_to"))
    FREQUENCY_RANGE_INVALID = ("frequency_range_invalid", field("frequency_max must be greater than frequency_min"))
    FREQUENCY_CENTER_OUT_OF_RANGE = ("frequency_center_out_of_range", field("frequency_center must lie between frequency_min and frequency_max"))
    DISAPPEARED_BEFORE_OBSERVED = ("disappeared_before_observed", field("disappeared_at must not be before observed_at"))
    OBSERVED_AFTER_DISAPPEARED = ("observed_after_disappeared", field("observed_at must not be after disappeared_at"))
    BEFORE_ID_NEEDS_FIRST_PAGE_NEWEST_FIRST = ("before_id_needs_first_page_newest_first", field(
        "before_id pages by itself: use it with page 1 and a descending sort_order"))
    TIME_OUT_OF_RANGE = ("time_out_of_range", field(
        "Time must be between {earliest} and {latest}", earliest=str, latest=str))
    PLACE_REQUIRED = ("place_required", field("Give place_id or place_text"))
    PLACE_CONFLICT = ("place_conflict", field("Give place_id or place_text, not both"))
    PLACE_PARENT_NEEDS_TEXT = ("place_parent_needs_text", field("place_parent_id goes with place_text only"))
    PLACE_COORDINATES_PAIR = ("place_coordinates_pair", field("Give latitude and longitude together"))
    PLACE_PARENT_LEVEL = ("place_parent_level", field("The parent of a new place is a hromada or a raion"))
    IDEMPOTENCY_KEY_INVALID = ("idempotency_key_invalid", field(
        "Idempotency-Key must be 16 to 64 characters: letters, digits, - and _"))


PROBLEM_ENUMS = (AuthErrorCode, AccessErrorCode, ErrorCode)
ALL_CODE_ENUMS = PROBLEM_ENUMS + (FieldErrorCode,)


_PROBLEM_TYPES: Dict[str, ProblemType] = {member.value: member for cls in PROBLEM_ENUMS for member in cls}


def problem_type(code: str) -> Optional[ProblemType]:
    """The problem type of a code, None for a code the catalog does not have"""
    return _PROBLEM_TYPES.get(code)
