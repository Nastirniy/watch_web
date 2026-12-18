from datetime import datetime, timezone
from functools import partial
from typing import Annotated, List, Optional, Tuple

from fastapi import APIRouter, Depends, Form, Path, Query, Request, status
from sqlalchemy import func
from sqlalchemy.exc import DataError, IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.helpers.audit_helper import client_info
from app.backend.api.shared.helpers.db_errors import is_unique_violation, unique_violation_as
from app.backend.api.v1.models.query.users import UserFilterParams
from app.backend.api.v1.models.request.assignments import AssignmentCreate, SystemAssignmentCreate
from app.backend.api.v1.models.request.users import UserCreateForm, UserUpdateForm
from app.backend.api.v1.models.response.assignments import AssignmentResponse, SystemAssignmentResponse
from app.backend.api.v1.models.response.auth import SessionsEndedResponse, UserSessionResponse, build_session_response
from app.backend.api.v1.models.response.users import UserResponse, user_to_response, users_to_response
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.require import require
from app.backend.auth.roles.assignments import (
    as_seen_by,
    assignment_views,
    change_user_type,
    create_assignment,
    delete_assignment,
    move_base_role,
    plan_base_role_move,
)
from app.backend.auth.roles.integrity import lock_administrators
from app.backend.auth.roles.privileges import (
    check_admin_kept,
    check_an_admin_remains,
    check_grant_at,
    check_target_user,
    holds_admin_at_root,
    role_permission_names,
)
from app.backend.auth.roles.system_assignments import (
    create_system_assignment,
    delete_system_assignment,
    system_assignment_views,
)
from app.backend.auth.roles.user_types import USER_TYPES
from app.backend.auth.service import AuthService
from app.backend.auth.session import sessions as session_lifetimes
from app.backend.auth.tree.scope import ROOT, Node, home_node
from app.backend.enums.audit import AuditEvent
from app.backend.enums.errors import AccessErrorCode, ErrorCode
from app.backend.enums.general import (
    Permissions,
    SessionEndReason,
    SessionRevokeCause,
    SessionStatus,
    UserType,
)
from app.backend.enums.media_types import ContentType
from app.backend.enums.routes import UserRoutes
from app.backend.errors.coded import CodedError
from app.backend.errors.openapi import GUARDED, problems
from app.backend.errors.problems import ApiError
from app.backend.filters.user_filter import UserFilterService
from app.backend.models.post import Post
from app.backend.models.role import Role
from app.backend.models.role_assignment import RoleAssignment, scope_columns
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.session_liveness import live_clause
from app.backend.models.system_role_assignment import SystemRoleAssignment
from app.backend.models.user import User, UserSession
from app.backend.models.user_certificate import UserCertificate
from app.backend.services.audit import create_audit_log, home_scope, node_name, role_name
from app.backend.services.certificates.user_certificates import (
    MAX_CERTIFICATE_BYTES,
    WriteAudit,
    add_uploaded_certificate,
)
from app.backend.services.events import publish_session_changed, publish_user_changed
from app.backend.services.scope.units import membership_nodes
from app.backend.utils.content_type import parse_content_type
from app.backend.utils.db_errors import is_data_too_long
from app.backend.utils.logging_config import get_api_logger
from app.backend.utils.row_locks import lock as lock_row
from app.backend.utils.row_locks import lock_all, lock_first

router = APIRouter(prefix=UserRoutes.BASE.value, tags=[UserRoutes.tag()])
_logger = get_api_logger()


def taken_error_code(exc: IntegrityError) -> ErrorCode | None:
    """The problem for a unique violation on users.username, user_certificates.fingerprint_hash or the unique index of
    role_assignments (a type change met a concurrent assignment of the new base role at the same node), otherwise None.

    e.orig holds only the database message (sqlite: "users.username", MySQL: the key name, which contains the column);
    str(exc) also carries the SQL, which names every column, so it is never searched.
    """
    if not is_unique_violation(exc):
        return None
    message = str(exc.orig)
    if "username" in message:
        return ErrorCode.USERNAME_TAKEN
    if "fingerprint_hash" in message:
        return ErrorCode.CERTIFICATE_TAKEN
    if "uq_role_assignments_user_role_scope" in message or "role_assignments.scope_key" in message:
        return ErrorCode.ASSIGNMENT_EXISTS
    return None

# PATCH /users/{id} reads form fields only; a JSON body would reach the route with every field unset
FORM_CONTENT_TYPES = (ContentType.MULTIPART_FORM_DATA.value, ContentType.FORM_URLENCODED.value)


async def _base_assignments(
        session: AsyncSession, auth: AuthContext, user_type: UserType, home: Node,
) -> List[Tuple[Role, Optional[Node]]]:
    """The first assignments of a new user, the base roles of the type (auth/roles/user_types.py): the tree base role at
    the home node (auth/tree/scope.home_node: the home post, the home group, the root without a home; the root too for
    an at_root base role), each system base role without a node (None). The caller needs user.create covering the
    node of the tree base role (403 permission_required_for_action) and every permission of each base role where it
    acts, the root for a system role (403 grant_exceeds_own_permissions)."""
    spec = USER_TYPES[user_type]
    tree = spec.tree_base
    node = ROOT if tree.at_root else home
    AccessControlService.check_covers(auth, Permissions.USER_CREATE, node, "create_user")
    base: List[Tuple[Role, Optional[Node]]] = []
    for item in (tree, *spec.system_bases):
        role = (await session.exec(select(Role).where(col(Role.builtin_key) == item.role.value))).one()
        check_grant_at(auth, await role_permission_names(session, [role.id]), node if item is tree else ROOT)
        base.append((role, node if item is tree else None))
    return base


async def _home_post(session: AsyncSession, post_id: int, refuse_archived: bool) -> None:
    """The post asked for as a home node exists (404 post_not_found) and, where it becomes the home
    (refuse_archived), is not archived (409 post_archived). After the scope checks of the caller. Plain columns of
    the row _lock_home_node locked, never the Post entity (its presence subqueries)."""
    archived = (await session.exec(select(Post.is_deleted).where(col(Post.id) == post_id))).first()
    if archived is None:
        raise ApiError(ErrorCode.POST_NOT_FOUND, post_id=post_id)
    if archived and refuse_archived:
        raise ApiError(ErrorCode.POST_ARCHIVED, post_id=post_id)


async def _home_group(session: AsyncSession, group_id: int, refuse_archived: bool) -> None:
    """The group asked for as a home node exists (404 scope_group_not_found) and, where it becomes the home
    (refuse_archived), is not archived (409 scope_group_archived). After the scope checks of the caller."""
    archived = (await session.exec(select(ScopeGroup.is_deleted).where(col(ScopeGroup.id) == group_id))).first()
    if archived is None:
        raise ApiError(ErrorCode.SCOPE_GROUP_NOT_FOUND)
    if archived and refuse_archived:
        raise ApiError(ErrorCode.SCOPE_GROUP_ARCHIVED, group_id=group_id)


def _username_taken(username: str, exclude_user_id: Optional[int] = None) -> SelectOfScalar[User]:
    """Case-insensitive lookup: "Ivan" and "ivan" are the same username"""
    query = select(User).where(func.lower(User.username) == username.lower())
    if exclude_user_id is not None:
        query = query.where(col(User.id) != exclude_user_id)
    return query


@router.get(
    UserRoutes.ROOT.value,
    responses=problems(AccessErrorCode.FILTER_OUTSIDE_SCOPE, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *GUARDED),
)
async def list_users(
        filters: Annotated[UserFilterParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW]))]
) -> List[UserResponse]:
    """
    List users with filters.

    The users user.view covers by their home node, and the caller: a home post where user.view is in effect, a home
    group (a corps, a brigade or a plain group) with user.view held at the group or above it (a grant below the
    home group does not cover its staff); users without a home only with user.view at the root. Archived users only
    with include_deleted (requires user.archive), and only where user.archive covers them the same way.

    post_ids, group_ids, corps_ids and brigade_ids (any of each; every field given holding) match the home node (the
    home post there, or the home group at the node or below it) or an assignment at the node or below, chosen by
    membership (any, home, assigned). They keep the nodes within the
    caller's rights, whatever the membership: a post where user.view is in effect, a group the caller may be told of
    (inside a subtree where scope_group.view is held, or on one path with a node where user.view is held: the user
    records name those units anyway); the other ids are dropped, and a field with none inside answers 403
    filter_outside_scope (the same body for an unknown id). An assignment counts only at a node the caller may name
    (the rule of GET /users/{user_id}/assignments: a post where post.view is in effect, a group as above), so a unit
    above a hidden assignment never matches through it. role_ids (users holding any of the roles) only narrows.
    """
    current_user = auth.user
    archived = AccessControlService.archived_user_scope(auth, filters)
    filters = AccessControlService.narrow_scope_filters(auth, filters, posts=[Permissions.USER_VIEW],
                                                        records=[Permissions.USER_VIEW])
    scope = auth.user_scope(Permissions.USER_VIEW)     # by home node; post_ids is a membership, not the scope

    query = select(User)
    query = UserFilterService.apply_filters(query, filters, scope, archived, caller_id=current_user.id,
                                            unit_nodes=membership_nodes(auth.tree, filters),
                                            assigned_nodes=membership_nodes(auth.tree, filters, live_only=True,
                                                                            named=partial(AccessControlService.node_named, auth)))
    result = await session.exec(query)
    users = result.all()

    _logger.info(f"User {current_user.username} listed {len(users)} users "
                 f"(scope={'all' if scope.everyone else 'home nodes covered'})")

    return await users_to_response(session, auth.tree, users)


@router.post(
    UserRoutes.ROOT.value,
    responses=problems(
        ErrorCode.CERTIFICATE_FILE_EMPTY, ErrorCode.CERTIFICATE_INVALID, ErrorCode.CERTIFICATE_TAKEN,
        ErrorCode.USERNAME_OR_CERTIFICATE_TAKEN, ErrorCode.USERNAME_TAKEN, ErrorCode.POST_NOT_FOUND,
        ErrorCode.POST_ARCHIVED, ErrorCode.SCOPE_GROUP_NOT_FOUND, ErrorCode.SCOPE_GROUP_ARCHIVED,
        ErrorCode.CERTIFICATE_FILE_TOO_LARGE, ErrorCode.DATA_TOO_LONG,
        AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *GUARDED,
    ),
)
async def create_user(
        request: Request,
        user_data: Annotated[UserCreateForm, Form()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_CREATE]))]
) -> UserResponse:
    """
    Create a new user, optionally with a certificate file the user logs in with

    With certificate (PEM or DER) the user gets a certificate row (source uploaded) with its plain values (CN,
    serial, validity), the hashes the login matches and certificate_label as its readable name (default: the CN cut to
    64 characters). The same certificate registered already, for any user, answers 400 certificate_taken; an expired
    one is accepted. Without a certificate the user exists but cannot log in until one is issued or uploaded. A
    certificate needs what POST /users/{user_id}/certificates/upload needs: certificate.view and certificate.create in
    effect at the new user's home node (the home post, the home group, the root without a home), else 403
    permission_required_for_action (missing names the first one lacking) and nothing is written.

    The form fields are described by UserCreateForm. The home node is post_id (a home post) or home_group_id (a
    scope group of any kind: the staff of a corps, a brigade or a plain group), never both (422 home_node_conflict
    on home_group_id), or none. The user gets the base roles of user_type (GET /user-types): the tree base role at
    the home node, or at the root without a home or for a type whose base role acts at the root
    (system_administrator), and the system base roles. The caller needs user.create covering that node (403
    permission_required_for_action; for a group: held at the group or above it) and every permission of each base
    role where it acts (403 grant_exceeds_own_permissions). These checks answer first: a post_id or home_group_id
    outside the caller's scope gets the same 403 whether the post or group exists, is archived or not. An unknown
    post answers 404 post_not_found and an archived post 409 post_archived (it cannot be the home post); an unknown
    group 404 scope_group_not_found and an archived group 409 scope_group_archived.
    """
    current_user = auth.user
    certificate = user_data.certificate

    # The first statement of the write: the home node (post or group) locked shared before any read. The insert of
    # the user checks the foreign key against that row, and a concurrent archive of the node committed after this
    # request's first read answered 1020 there (measured on MariaDB 11.8, 2026-12-10: 13 of 20 pairs for a group, 15
    # of 20 for a post)
    await _lock_home_node(session, user_data.post_id, user_data.home_group_id, first=True)
    # Scope before the node: an outsider gets the same 403 for an unknown, an archived and a live post or group
    # outside it
    home = home_node(user_data.post_id, user_data.home_group_id)
    base_roles = await _base_assignments(session, auth, user_data.user_type, home)
    if certificate is not None:
        # A login certificate is registered for the new user: the rule of the certificate upload
        for permission in (Permissions.CERTIFICATE_VIEW, Permissions.CERTIFICATE_CREATE):
            AccessControlService.check_covers(auth, permission, home, "register_certificate")
    if user_data.post_id is not None:
        await _home_post(session, user_data.post_id, refuse_archived=True)
    elif user_data.home_group_id is not None:
        await _home_group(session, user_data.home_group_id, refuse_archived=True)

    # Check if user already exists
    result = await session.exec(_username_taken(user_data.username))
    if result.first():
        raise ApiError(ErrorCode.USERNAME_TAKEN)

    # The certificate file before anything is written; it is parsed when its row is registered
    cert_data = None
    if certificate is not None:
        cert_data = await certificate.read()
        if len(cert_data) == 0:
            raise ApiError(ErrorCode.CERTIFICATE_FILE_EMPTY)
        if len(cert_data) > MAX_CERTIFICATE_BYTES:
            raise ApiError(ErrorCode.CERTIFICATE_FILE_TOO_LARGE, max_bytes=MAX_CERTIFICATE_BYTES)

    user = User(
        username=user_data.username,
        username_alias=user_data.username_alias,
        post_id=user_data.post_id,
        home_group_id=user_data.home_group_id,
        user_type=user_data.user_type.value,
    )
    session.add(user)

    try:
        # The user, its assignment and its certificate are written by one commit: a user never exists without an
        # assignment, a refused certificate leaves no user
        await session.flush()
        for base_role, node in base_roles:
            if node is None:
                session.add(SystemRoleAssignment(user_id=user.id, role_id=base_role.id, created_by=current_user.id))
            else:
                session.add(RoleAssignment(user_id=user.id, role_id=base_role.id, created_by=current_user.id,
                                           **scope_columns(node)))
        certificate_row = None
        if cert_data is not None:
            try:
                certificate_row = await add_uploaded_certificate(
                    session, user, cert_data, user_data.certificate_label, current_user.id,
                    _certificate_upload_audit(session, request, auth, user))
            except CodedError as exc:
                await session.rollback()
                raise ApiError.from_coded(exc) from exc
        certificate_id = certificate_row.id if certificate_row is not None else None
        await session.refresh(user)

        # The audit row joins the same transaction: one commit
        await create_audit_log(
            session,
            AuditEvent.USER_CREATE,
            params={"username": user.username, "user_type": user.user_type},
            scope=home_scope(user),
            resource_id=user.id,
            user_id=current_user.id,
            new_values={
                **user.model_dump(),
                "assignments": [{"role_id": role.id, "scope": node.key} for role, node in base_roles if node],
                "system_assignments": [{"role_id": role.id} for role, node in base_roles if node is None],
                "certificate_id": certificate_id,
            },
            **client_info(request, auth)
        )
        publish_user_changed(session, user.id, home_scope(user))
        await session.commit()

        _logger.info(f"User {current_user.username} created user {user_data.username} ({user.user_type}), "
                     f"certificate_id={certificate_id}")

        return await user_to_response(session, auth.tree, user)
    except (IntegrityError, DataError) as e:
        await session.rollback()
        if is_data_too_long(e):
            raise ApiError(ErrorCode.DATA_TOO_LONG) from e
        if isinstance(e, IntegrityError) and is_unique_violation(e):
            raise ApiError(ErrorCode.USERNAME_OR_CERTIFICATE_TAKEN) from e
        raise


def _certificate_upload_audit(session: AsyncSession, request: Request, auth: AuthContext, owner: User) -> WriteAudit:
    """The audit row user_certificate.upload of a certificate file sent with POST /users, in the transaction of the
    user (the same row as POST /users/{id}/certificates/upload)"""
    async def write(row: UserCertificate, params: dict) -> None:
        await create_audit_log(
            session,
            AuditEvent.USER_CERTIFICATE_UPLOAD,
            params={"username": owner.username, **params},
            scope=home_scope(owner),
            resource_id=row.id,
            user_id=auth.user.id,
            **client_info(request, auth),
        )
    return write


async def _lock_role_then_user(session: AsyncSession, user_id: int, role_id: int, node: Node = ROOT) -> User:
    """The locks of an assignment write, in one order, before any plain read: the administrators' lock, the role row
    (shared), the node of a tree assignment (shared, _lock_node), then the user. Locking the User entity reads the
    presence subqueries (models/presence_properties.py), a plain read that takes the snapshot on MariaDB: the role
    is locked before it, so a concurrent edit of the role's permissions is seen whole, before or after (R40), never a
    1020; so is the node: the insert of the assignment checks its foreign key against the post or group row, a
    locking read that answered 1020 when a move, an archive or an edit of the node committed after the snapshot
    (stage 9, live). Every API write of the role assignments of an existing user (the grants, the deletes, a type
    change and a home move) begins with the administrators' lock; not so the base roles of a new user (create_user),
    the permanent delete of a role (DELETE /roles/{id}: only archived holders, under the role lock) and seeding.
    Why the lock: the unique index (user_id, role_id, scope_key) puts the last gap of one
    user next to the first rows of the next one, and a grant that meets a removed duplicate there takes a shared
    lock on the next user's first row, which a home move or type change of that user holds and then deletes
    (1213); one after another, they meet no cycle."""
    await lock_administrators(session)
    await lock_row(session, select(Role.id).where(col(Role.id) == role_id), shared=True)
    await _lock_node(session, node)
    user = await lock_row(session, select(User).where(col(User.id) == user_id))
    if not user:
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    return user


async def _lock_node(session: AsyncSession, node: Node, first: bool = False) -> None:
    """A post or group row locked shared by id with plain columns, never the Post entity (its presence subqueries
    are a plain read); nothing for the root. Before the user, whose entity lock takes the snapshot on MariaDB: a
    write whose foreign key names the node (users.post_id / home_group_id, role_assignments.scope_post_id /
    scope_group_id) checks it against that row with a locking read, so a concurrent move, archive or edit of the
    node must be seen whole, before or after, never a 1020. Shared: writes that name one node run side by side, and
    a move or archive of a post or a unit takes the row FOR UPDATE and never the administrators' lock, a user or a
    role row, so the order administrators, (role,) node, user meets no cycle. The id comes from the client and may
    not exist, as the role id of _lock_role_then_user: the stated exception to "never lock a row that may not
    exist"."""
    take = lock_first if first else lock_row
    if node.kind == "post":
        await take(session, select(Post.id, Post.is_deleted).where(col(Post.id) == node.id), shared=True)
    elif node.kind == "group":
        await take(session, select(ScopeGroup.id, ScopeGroup.is_deleted).where(col(ScopeGroup.id) == node.id),
                   shared=True)


async def _lock_home_node(session: AsyncSession, post_id: Optional[int], home_group_id: Optional[int],
                          first: bool = False) -> None:
    """The post or group a request names as the home of a user, locked shared (_lock_node): after the
    administrators' lock and before the user in an update, as the first statement of the write (first) in a create.
    A concurrent archive of the node is seen whole, before or after (409 post_archived / scope_group_archived, or
    the home set first). Locked whether or not the request turns out to be a move (unknown before the user is read).
    A user's home move is no tree move: it takes no move locks and a node with a waiting move is not busy for it."""
    if post_id is not None:
        await _lock_node(session, Node.post(post_id), first)
    elif home_group_id is not None:
        await _lock_node(session, Node.group(home_group_id), first)


async def _lock_user_and_roles(session: AsyncSession, user_id: int, post_id: Optional[int] = None,
                               home_group_id: Optional[int] = None) -> User:
    """The locks of a type change and of a home move (both change assignments: the base role follows the home), in
    one order, before any plain read: the administrators' lock, the node that
    becomes the user's home (post_id or home_group_id of the request, _lock_home_node), the user row (its id
    only), the user's assignments and their roles (shared), then the user entity. Locking the User entity reads the
    presence subqueries, a plain read that takes the snapshot on MariaDB: a permission added to one of the roles
    meanwhile (the role edit locks the role row first and reads the types of its holders) is seen whole, before or
    after, and one of the two answers 409, never both succeed. The assignments of the user stay as read: every
    writer of them locks the user first. An archived user takes no role locks (the route answers 404)."""
    await lock_administrators(session)
    await _lock_home_node(session, post_id, home_group_id)
    found = await lock_row(session, select(User.id, User.is_deleted).where(col(User.id) == user_id))
    if found is not None and not found[1]:
        role_ids = {
            *await lock_all(session, select(RoleAssignment.role_id).where(col(RoleAssignment.user_id) == user_id), shared=True),
            *await lock_all(session, select(SystemRoleAssignment.role_id).where(col(SystemRoleAssignment.user_id) == user_id),
                            shared=True),
        }
        if role_ids:
            await lock_all(session, select(Role.id).where(col(Role.id).in_(sorted(role_ids))).order_by(col(Role.id)), shared=True)
    user = await lock_row(session, select(User).where(col(User.id) == user_id))
    if not user:
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    return user


async def _get_user_or_404(session: AsyncSession, user_id: int, lock: Optional[str] = None) -> User:
    """The user, archived or not (each route decides what an archived user means after its scope check).

    lock (utils/row_locks.py) for writes: "user" locks the row as the first statement of the write, so changes of one
    user, its assignments included, run one after another and each sees the one before (a user keeps at least one
    assignment); "administrators" first locks the built-in admin role (lock_administrators) for writes that may take
    it from someone, then the user. A write that names a home node or changes the type takes _lock_user_and_roles."""
    query = select(User).where(col(User.id) == user_id)
    if lock == "administrators":
        await lock_administrators(session)
        user = await lock_row(session, query)
    elif lock == "user":
        user = await lock_first(session, query)
    else:
        user = (await session.exec(query)).first()
    if not user:
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    return user


@router.get(
    UserRoutes.USER_BY_ID.value,
    responses=problems(AccessErrorCode.USER_SELF_ONLY, ErrorCode.USER_NOT_FOUND, *GUARDED),
)
async def get_user(
        user_id: Annotated[int, Path(ge=1)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW]))]
) -> UserResponse:
    """Get user by ID - visible to the user itself and to callers with user.view covering the user by their home
    node: in effect at the home post, held at the home group or above it (a grant below the home group does not
    cover its staff), at the root for a user without a home; an archived user also needs user.archive covering
    them"""
    user = await _get_user_or_404(session, user_id)

    # Visibility before the state: an outsider gets the same 403 for an archived and a live user
    AccessControlService.check_user_view(auth, user)

    # Archived users are for those who manage the archive where the user belongs
    if user.is_deleted and not auth.covers_user(Permissions.USER_ARCHIVE, user):
        raise ApiError(ErrorCode.USER_NOT_FOUND)

    return await user_to_response(session, auth.tree, user)


@router.patch(
    UserRoutes.USER_BY_ID.value,
    responses=problems(
        ErrorCode.CANNOT_DEACTIVATE_SELF, ErrorCode.USERNAME_TAKEN, ErrorCode.POST_NOT_FOUND, ErrorCode.POST_ARCHIVED,
        ErrorCode.SCOPE_GROUP_NOT_FOUND, ErrorCode.SCOPE_GROUP_ARCHIVED, ErrorCode.USER_NOT_FOUND, ErrorCode.FORM_CONTENT_TYPE_REQUIRED, ErrorCode.LAST_ADMIN_REQUIRED,
        ErrorCode.CANNOT_REMOVE_OWN_ADMIN, ErrorCode.USER_TYPE_CEILING_EXCEEDED, ErrorCode.ASSIGNMENT_EXISTS,
        AccessErrorCode.USER_SELF_ONLY, AccessErrorCode.TARGET_USER_MORE_PRIVILEGED,
        AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, *GUARDED,
    ),
)
async def update_user(
        request: Request,
        user_id: Annotated[int, Path(ge=1)],
        update_data: Annotated[UserUpdateForm, Form()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_UPDATE]))]
) -> UserResponse:
    """
    Update user fields - all fields are optional

    Supports updating:
    - username: Unique username (3-50 characters)
    - username_alias: User's display name (1-255 characters)
    - post_id: Home post (membership: who manages the user; it grants nothing by itself). Moving the user needs
      user.update covering the new post too (403 permission_required_for_action, the same for an unknown or
      archived post outside the caller's scope); inside it an unknown post answers 404 post_not_found and an
      archived one 409 post_archived (sending the current home post again changes nothing and is accepted). A
      home group the user had is cleared
    - home_group_id: Home group instead of a home post (a scope group of any kind: the staff of a corps, a brigade
      or a plain group); never together with post_id (422 home_node_conflict on home_group_id). The same rules:
      a move needs user.update covering the new group too, held at the group or above it (403
      permission_required_for_action, the same for an unknown or archived group outside the caller's scope);
      inside it an unknown group answers 404 scope_group_not_found and an archived one 409 scope_group_archived
      (the current home group sent again is accepted). The home post the user had is cleared. A group with a
      waiting move (GET /moves/{id}) can become a home. A home cannot be removed here
    - a home move, to a post or a group, takes the base role of the user's type along: the assignment of the
      type's built-in tree role at the old home node (at the root for a user who had no home) is removed and the
      role is given at the new home (a new assignment id; one the user already has there is kept and the old one
      only removed). Every other assignment stays: roles given by hand, the base role at any other node, a base role
      that acts at the root (system_administrator) and the system roles. It is a grant at the new home: the caller
      needs user.update and every permission of the base role there (403 grant_exceeds_own_permissions, answered
      like the move_user 403 before the state of the new node; nothing is moved then). With user_type in the same
      request the answer is that of two requests, the type change and then the move: the base role that moves and
      must be grantable at the new home is the new type's, and the user ends with it at the new home, once. A new
      type whose base role acts at the root (system_administrator) puts it at the root; a change away from
      system_administrator leaves administrator at the root (the type change keeps the node), and only a user who
      had no home takes it to the new home
    - is_active: User's active status (boolean)
    - user_type: Another type (GET /user-types). Every assignment of the old type's built-in role gets the new type's
      built-in role at the same node (at the root when the new one holds system permissions, as for a new user; an
      assignment of the new role the user already has at that node is kept and the old one merged into it). The
      caller needs user.update and every permission of the new built-in role at each of these nodes and at the node
      a new user of the type would get it (the home post or group; the root without a home or for a system role), also when
      nothing is replaced (403 grant_exceeds_own_permissions); every other assignment, those of archived roles
      included, must fit the ceiling of the new type (409 user_type_ceiling_exceeded with the assignments and their
      excess_permissions; a node the caller cannot see is hidden, as in GET /{user_id}/assignments). A concurrent
      assignment of the new built-in role at the same node answers 409
      assignment_exists. The user's sessions end (revoke_cause user_type_changed), so the web never shows the pages
      of the old type. The same type again changes nothing.

    Only provided fields will be updated. Archived users answer 404 until restored (POST /{user_id}/restore).
    Certificates are not changed here: a new one is issued or uploaded and the old one revoked (a certificate form
    field is ignored).
    The fields are form fields: any other body (JSON included) answers 415 instead of being ignored.

    Changing a user needs the user visible to the caller (user.view covering them, as GET /users/{user_id}: 403
    user_self_only), user.update covering them (in effect at their home post, held at their home group or above
    it, at the root for a user without a home) and, for
    another user, that the caller could grant every assignment they have, each with all of its role's permissions
    whatever the user's type puts in effect (403 target_user_more_privileged); this
    answers before the archived state of the user. A deactivation or a type change that takes the last effective
    administrator away answers 409 last_admin_required, and a caller who is one cannot stop being one (409
    cannot_remove_own_admin). An effective administrator is an active, not archived user holding the built-in
    system_administrator system role and administrator at the root, whose user type puts both in effect and, where
    login requires a client certificate (every environment but development), with an active certificate.
    """
    current_user = auth.user
    raw_type = (request.headers.get("content-type") or "").strip()
    parsed_type = parse_content_type(raw_type)
    if raw_type and (parsed_type is None or parsed_type.essence not in FORM_CONTENT_TYPES):
        raise ApiError(
            ErrorCode.FORM_CONTENT_TYPE_REQUIRED,
            headers={"Accept-Patch": ", ".join(FORM_CONTENT_TYPES)},
            content_type=parsed_type.essence if parsed_type is not None else None,   # never the header as sent
        )

    if update_data.user_type is not None or update_data.post_id is not None or update_data.home_group_id is not None:
        # A type change and a home move both change assignments (the base role follows the home)
        user = await _lock_user_and_roles(session, user_id, update_data.post_id, update_data.home_group_id)
    else:
        user = await _get_user_or_404(session, user_id, lock="administrators")
    # Scope before the state: an outsider gets the same 403 for an archived and a live user
    target_grants = await check_target_user(session, auth, user, Permissions.USER_UPDATE)
    if user.is_deleted:
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    # Before any change is written (the guard below counts only a change that takes an effective administrator away)
    target_was_admin = await holds_admin_at_root(session, user.id)

    # Store old values for auditing
    old_values = user.model_dump()
    old_home = home_scope(user)
    base_move = None
    # The type the request leaves the user with decides which base role follows the home (None: the type stays)
    new_type = (update_data.user_type
                if update_data.user_type is not None and update_data.user_type.value != user.user_type else None)

    if update_data.username is not None:
        existing_username = await session.exec(_username_taken(update_data.username, exclude_user_id=user_id))
        if existing_username.first():
            raise ApiError(ErrorCode.USERNAME_TAKEN)
        user.username = update_data.username

    if update_data.post_id is not None:
        moving = update_data.post_id != user.post_id
        if moving:
            # A move: user.update must cover the new home post as well as the old one (check_target_user). Scope
            # before the post: an outsider gets the same 403 for an unknown, an archived and a live post outside it
            AccessControlService.check_covers(auth, Permissions.USER_UPDATE, Node.post(update_data.post_id), "move_user")
            # The base role of the type follows the home: a grant at the new node, checked before its state too
            base_move = await plan_base_role_move(session, auth, user, old_home, Node.post(update_data.post_id),
                                                  new_type)
        await _home_post(session, update_data.post_id, refuse_archived=moving)
        user.post_id = update_data.post_id
        user.home_group_id = None       # one home node

    if update_data.home_group_id is not None:
        # The request model refuses both homes at once. The same checks as for a post; the group row is locked
        # (shared) since _lock_home_node, so what is read here stays until the commit
        new_home = Node.group(update_data.home_group_id)
        moving = old_home != new_home
        if moving:
            AccessControlService.check_covers(auth, Permissions.USER_UPDATE, new_home, "move_user")
            base_move = await plan_base_role_move(session, auth, user, old_home, new_home, new_type)
        await _home_group(session, update_data.home_group_id, refuse_archived=moving)
        user.home_group_id = update_data.home_group_id
        user.post_id = None             # one home node

    if update_data.username_alias is not None:
        user.username_alias = update_data.username_alias

    deactivating = False
    if update_data.is_active is not None:
        if update_data.is_active is False and user.id == current_user.id:
            raise ApiError(ErrorCode.CANNOT_DEACTIVATE_SELF)
        deactivating = user.is_active and not update_data.is_active
        user.is_active = update_data.is_active

    # Update timestamp
    user.updated_at = datetime.now(timezone.utc)
    session.add(user)

    # Everything below writes (the type change's reads flush the fields changed above): a unique index that refuses
    # a row a concurrent request took after the checks above answers its 409 / 400 instead of a 500, and the audit
    # row is written in the same transaction as the change
    try:
        # Spec section 6 rule 4 (auth/roles/assignments.py): None when the type stays the same
        type_change = None
        if update_data.user_type is not None:
            type_change = await change_user_type(session, auth, user, update_data.user_type, target_grants)
        # The base role at the old home goes to the new one (auth/roles/assignments.py), after a type change of the same
        # request, as two requests would: the role that moves is the new type's
        moved_base = await move_base_role(session, auth, user, base_move) if base_move is not None else None

        # Deactivation and a new type end every live session in the same transaction as the change, so the user's
        # tokens stop working the moment the update is committed (the request dependency rejects them). A new type
        # changes the pages of the web client: a login of the old type must not keep showing them.
        revoke_cause = (SessionRevokeCause.ACCOUNT_DEACTIVATED if deactivating
                        else SessionRevokeCause.USER_TYPE_CHANGED if type_change is not None else None)
        invalidated_count = 0
        if revoke_cause:
            invalidated_count = await AuthService.invalidate_all_user_sessions(
                session=session,
                user_id=user_id,
                cause=revoke_cause,
                actor_user_id=current_user.id,
                ip_address=request.client.host if request.client else None,
                user_agent=request.headers.get("user-agent"),
                commit=False
            )
            _logger.info(
                f"User {current_user.username} updated user {user.username} ({revoke_cause.value}), "
                f"invalidated {invalidated_count} active sessions"
            )

        if type_change is not None:
            # The old type's built-in role may have been the admin role at the root, and the new type's boundary
            # may leave the administrator roles out: the caller stays an administrator, and one remains (a
            # deactivation too)
            await check_admin_kept(session, auth, type_change.admin_held_before, target_was_admin)
        elif deactivating and target_was_admin:
            # May take the last effective administrator away (deactivating oneself is refused above)
            await check_an_admin_remains(session)
        elif moved_base is not None and target_was_admin and moved_base.old_home == ROOT:
            # No catalog of today reaches this (a type of an effective administrator has an at_root base role, which
            # never moves): the guard of every write that takes an assignment from the root, should a type change that
            await check_admin_kept(session, auth, held_before=user.id == current_user.id)

        new_values = user.model_dump()
        if moved_base is not None:
            new_values["moved_assignments"] = [moved_base.entry]
        if type_change is not None:
            new_values["replaced_assignments"] = type_change.replaced
            new_values["removed_system_assignments"] = type_change.system_removed
            new_values["added_system_assignments"] = type_change.system_added
        await create_audit_log(
            session,
            AuditEvent.USER_UPDATE,
            params={"username": user.username},
            scope=home_scope(user),
            resource_id=user.id,
            user_id=current_user.id,
            old_values=old_values,
            new_values=new_values,
            **client_info(request, auth)
        )
        if moved_base is not None:
            # The same rows as DELETE and POST /{user_id}/assignments write, each at its node (the readers of the
            # audit log of the old and of the new unit see their half); their event is the user.changed below
            moved_role = await role_name(session, moved_base.role_id)
            await create_audit_log(
                session,
                AuditEvent.ROLE_ASSIGNMENT_DELETE,
                params={"username": user.username, "role_name": moved_role,
                        "node_name": await node_name(session, moved_base.old_home)},
                scope=moved_base.old_home,
                resource_id=moved_base.before["id"],
                user_id=current_user.id,
                old_values=moved_base.before,
                **client_info(request, auth)
            )
            if moved_base.after is not None:
                await create_audit_log(
                    session,
                    AuditEvent.ROLE_ASSIGNMENT_CREATE,
                    params={"username": user.username, "role_name": moved_role,
                            "node_name": await node_name(session, moved_base.new_home)},
                    scope=moved_base.new_home,
                    resource_id=moved_base.after["id"],
                    user_id=current_user.id,
                    new_values=moved_base.after,
                    **client_info(request, auth)
                )
        # One user.changed (at the old home too when it moved: those who lost sight of the user), session.changed
        # when the update ended sessions
        publish_user_changed(session, user.id, home_scope(user), old_home)
        if invalidated_count:
            publish_session_changed(session, user.id, home_scope(user))
        await session.commit()
        await session.refresh(user)

        _logger.info(f"User {current_user.username} updated user {user.username}")

        return await user_to_response(session, auth.tree, user)

    except IntegrityError as e:
        await session.rollback()
        # A concurrent request took the username or the new base role at the node after the checks
        code = taken_error_code(e)
        if code is None:
            raise
        raise ApiError(code) from e


@router.post(
    UserRoutes.USER_ARCHIVE.value,
    responses=problems(
        ErrorCode.CANNOT_ARCHIVE_SELF, ErrorCode.USER_NOT_FOUND, ErrorCode.LAST_ADMIN_REQUIRED,
        AccessErrorCode.USER_SELF_ONLY, AccessErrorCode.TARGET_USER_MORE_PRIVILEGED, *GUARDED,
    ),
)
async def archive_user(
        request: Request,
        user_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_ARCHIVE]))]
) -> UserResponse:
    """Archive a user (is_deleted=true): deactivates the account and invalidates its sessions.

    Nothing is removed: observations, media and role assignments of the user stay. The user is hidden from
    lists unless include_deleted=true. Undo with POST /{user_id}/restore. Already archived or unknown: 404.
    Needs user.view covering the user (403 user_self_only, as GET /users/{user_id}), user.archive covering the user
    and every assignment of the user grantable by the caller (403 target_user_more_privileged), answered before the archived state of the user, so an outsider gets the same 403
    for an archived and a live user.

    409 last_admin_required for the last effective administrator: an active, not archived user holding the built-in
    system_administrator system role and administrator at the root, whose user type puts both in effect and, where
    login requires a client certificate (every environment but development), with an active certificate.
    """
    current_user = auth.user
    user = await _get_user_or_404(session, user_id, lock="administrators")
    if user.id == current_user.id:
        raise ApiError(ErrorCode.CANNOT_ARCHIVE_SELF)
    # Scope before the state: an outsider gets the same 403 for an archived and a live user
    await check_target_user(session, auth, user, Permissions.USER_ARCHIVE)
    if user.is_deleted:
        raise ApiError(ErrorCode.USER_NOT_FOUND)

    target_was_admin = await holds_admin_at_root(session, user.id)
    old_values = user.model_dump()
    user.is_deleted = True
    user.is_active = False
    user.updated_at = datetime.now(timezone.utc)
    session.add(user)
    if target_was_admin:
        await check_an_admin_remains(session)

    ended = await AuthService.invalidate_all_user_sessions(
        session=session,
        user_id=user_id,
        cause=SessionRevokeCause.ACCOUNT_ARCHIVED,
        actor_user_id=current_user.id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        commit=False,
    )
    await create_audit_log(
        session,
        AuditEvent.USER_ARCHIVE,
        params={"username": user.username},
        scope=home_scope(user),
        resource_id=user.id,
        user_id=current_user.id,
        old_values=old_values,
        **client_info(request, auth)
    )
    publish_user_changed(session, user.id, home_scope(user))
    if ended:
        publish_session_changed(session, user.id, home_scope(user))
    await session.commit()
    await session.refresh(user)
    _logger.info(f"User {current_user.username} archived user {user.username}")
    return await user_to_response(session, auth.tree, user)


@router.post(
    UserRoutes.USER_RESTORE.value,
    responses=problems(
        ErrorCode.USER_NOT_FOUND, ErrorCode.USER_NOT_ARCHIVED, AccessErrorCode.USER_SELF_ONLY,
        AccessErrorCode.TARGET_USER_MORE_PRIVILEGED, *GUARDED,
    ),
)
async def restore_user(
        request: Request,
        user_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_ARCHIVE]))]
) -> UserResponse:
    """Restore an archived user (is_deleted=false, is_active=true): the account can log in again. Not archived: 409.
    Needs user.view covering the user (403 user_self_only, as GET /users/{user_id}), user.archive covering the user
    and every assignment of the user grantable by the caller (403 target_user_more_privileged), answered before the archived state of the user."""
    current_user = auth.user
    user = await _get_user_or_404(session, user_id, lock="user")
    # Scope before the state: an outsider gets the same 403 for an archived and a live user
    await check_target_user(session, auth, user, Permissions.USER_ARCHIVE)
    if not user.is_deleted:
        raise ApiError(ErrorCode.USER_NOT_ARCHIVED)

    old_values = user.model_dump()
    user.is_deleted = False
    user.is_active = True
    user.updated_at = datetime.now(timezone.utc)
    session.add(user)
    await create_audit_log(
        session,
        AuditEvent.USER_RESTORE,
        params={"username": user.username},
        scope=home_scope(user),
        resource_id=user.id,
        user_id=current_user.id,
        old_values=old_values,
        **client_info(request, auth)
    )
    publish_user_changed(session, user.id, home_scope(user))
    await session.commit()
    await session.refresh(user)
    _logger.info(f"User {current_user.username} restored user {user.username}")
    return await user_to_response(session, auth.tree, user)


@router.get(
    UserRoutes.USER_SESSIONS.value,
    responses=problems(ErrorCode.USER_NOT_FOUND, AccessErrorCode.USER_SELF_ONLY, *GUARDED),
)
async def list_user_sessions(
        *,
        user_id: Annotated[int, Path(ge=1)],
        include_ended: Annotated[
            bool,
            Query(description="Also list ended sessions, with end_reason and revoke_cause"),
        ] = False,
        limit: Annotated[int, Query(ge=1, le=500, description="Newest first")] = 50,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW]))]
) -> List[UserSessionResponse]:
    """Login sessions of a user, newest first. status is computed when read: online (a request within
    security.online_threshold_seconds), idle (live, client quiet) or ended; a session past its absolute end or
    idle timeout is ended even if nothing has recorded it yet. user.view must cover the user (403 user_self_only
    otherwise); an archived user, like GET /{user_id}, only for callers with user.archive covering them (404
    otherwise).

    Only the user themself sees the device of their sessions: for any other caller ip_address is masked to its
    network (IPv4 /16, IPv6 /48, CIDR form; null when the stored value is no address), user_agent is null and
    device_masked is true. id, status and times stay, so an administrator sees that a session exists and can end it
    (POST /users/{user_id}/sessions/{session_id}/end)."""
    target = await _get_user_or_404(session, user_id)
    # Visibility before the state: an outsider gets the same 403 for an archived and a live user
    AccessControlService.check_user_view(auth, target)
    if target.is_deleted and not auth.covers_user(Permissions.USER_ARCHIVE, target):
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    query = select(UserSession).where(col(UserSession.user_id) == user_id)
    if not include_ended:
        query = query.where(live_clause())
    rows = (await session.exec(query.order_by(col(UserSession.created_at).desc()).limit(limit))).all()
    now = datetime.now(timezone.utc)
    masked = target.id != auth.user.id
    return [build_session_response(row, session_lifetimes.session_state(row, now), masked) for row in rows]


@router.post(
    UserRoutes.USER_SESSIONS_END.value,
    responses=problems(
        ErrorCode.USER_NOT_FOUND, AccessErrorCode.USER_SELF_ONLY, AccessErrorCode.TARGET_USER_MORE_PRIVILEGED, *GUARDED,
    ),
)
async def end_user_sessions(
        request: Request,
        user_id: Annotated[int, Path(ge=1)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_UPDATE]))]
) -> SessionsEndedResponse:
    """Revoke every live session of a user (revoke_cause ended_by_admin); the account stays as it is and can log
    in again. The caller's own session ends too when user_id is the caller. Archived users: 404.
    Needs user.view covering the user (403 user_self_only, as GET /users/{user_id}), user.update covering the user
    and every assignment of the user grantable by the caller (403 target_user_more_privileged), answered before the
    archived state of the user."""
    target = await _get_user_or_404(session, user_id, lock="user")
    # Scope before the state: an outsider gets the same 403 for an archived and a live user
    await check_target_user(session, auth, target, Permissions.USER_UPDATE)
    if target.is_deleted:
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    ended = await AuthService.invalidate_all_user_sessions(
        session=session,
        user_id=user_id,
        cause=SessionRevokeCause.ENDED_BY_ADMIN,
        actor_user_id=auth.user.id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    _logger.info(f"User {auth.user.username} ended {ended} sessions of user_id={user_id}")
    return SessionsEndedResponse(ended_count=ended)


@router.post(
    UserRoutes.USER_SESSION_END.value,
    responses=problems(
        ErrorCode.USER_NOT_FOUND, ErrorCode.SESSION_NOT_FOUND, ErrorCode.SESSION_ALREADY_ENDED,
        AccessErrorCode.USER_SELF_ONLY, AccessErrorCode.TARGET_USER_MORE_PRIVILEGED, *GUARDED,
    ),
)
async def end_user_session(
        request: Request,
        user_id: Annotated[int, Path(ge=1)],
        session_id: Annotated[str, Path(max_length=128)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_UPDATE]))]
) -> UserSessionResponse:
    """Revoke one live session of a user (revoke_cause ended_by_admin). Ended already: 409 with its end_reason.
    Archived users: 404. Needs user.view covering the user (403 user_self_only, as GET /users/{user_id}), user.update
    covering the user and every assignment of the user grantable by the caller (403 target_user_more_privileged),
    answered before the archived state of the user and the session. The answer masks the device of the session for
    a caller other than the user, as GET /users/{user_id}/sessions does (device_masked)."""
    target = await _get_user_or_404(session, user_id, lock="user")
    # Scope before the state: an outsider gets the same 403 for an archived and a live user
    await check_target_user(session, auth, target, Permissions.USER_UPDATE)
    if target.is_deleted:
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    row = (await session.exec(
        select(UserSession).where(col(UserSession.id) == session_id, col(UserSession.user_id) == user_id)
    )).first()
    if not row:
        raise ApiError(ErrorCode.SESSION_NOT_FOUND)
    state = session_lifetimes.session_state(row)
    if state.status is SessionStatus.ENDED:
        await session_lifetimes.record_end(session, row, state, begin=False)   # the user is locked: a write began
        if state.end_reason:
            raise ApiError(ErrorCode.SESSION_ALREADY_ENDED, end_reason=state.end_reason.value)
        raise ApiError(ErrorCode.SESSION_ALREADY_ENDED)

    session_lifetimes.end(row, SessionEndReason.REVOKED, SessionRevokeCause.ENDED_BY_ADMIN)
    session.add(row)
    await create_audit_log(
        session,
        AuditEvent.SESSION_END,
        params={"username": target.username, "cause": SessionRevokeCause.ENDED_BY_ADMIN.value,
                "ended_session_id": row.id},
        scope=home_scope(target),
        resource_id=user_id,
        user_id=auth.user.id,
        **client_info(request, auth)
    )
    publish_session_changed(session, user_id, home_scope(target))
    await session.commit()
    await session.refresh(row)
    return build_session_response(row, session_lifetimes.session_state(row), masked=target.id != auth.user.id)


# Role assignments: a role held at one node of the scope tree (auth/roles/assignments.py has the rules and their order)

@router.get(
    UserRoutes.USER_ASSIGNMENTS.value,
    responses=problems(ErrorCode.USER_NOT_FOUND, AccessErrorCode.USER_SELF_ONLY, *GUARDED),
)
async def list_user_assignments(
        user_id: Annotated[int, Path(ge=1)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW]))]
) -> List[AssignmentResponse]:
    """The role assignments of a user, by id: the role and the node it applies to (root, group or post, with its
    name; the application name at the root), assignments of archived roles included (role.is_deleted: they grant
    nothing until the role is restored). user.view must cover the user (403 user_self_only otherwise); an archived user, like
    GET /{user_id}, only for callers with user.archive covering them (404 otherwise).

    An assignment at a node the caller cannot see stays in the list with the node hidden: scope null, node_visible
    false, id, role and created_at kept. A group is visible inside a subtree where the caller holds scope_group.view or
    on one path with a node where it holds user.view (the unit of a post it reads users at, the corps above it), a post
    where post.view is in effect, the root always; the caller's own assignments are always in full."""
    target = await _get_user_or_404(session, user_id)
    # Visibility before the state: an outsider gets the same 403 for an archived and a live user
    AccessControlService.check_user_view(auth, target)
    if target.is_deleted and not auth.covers_user(Permissions.USER_ARCHIVE, target):
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    return [AssignmentResponse.model_validate(view, from_attributes=True)
            for view in as_seen_by(auth, target.id, await assignment_views(session, target.id))]


@router.post(
    UserRoutes.USER_ASSIGNMENTS.value,
    status_code=status.HTTP_201_CREATED,
    responses=problems(
        ErrorCode.USER_NOT_FOUND, ErrorCode.ROLE_NOT_FOUND, ErrorCode.SCOPE_GROUP_NOT_FOUND, ErrorCode.POST_NOT_FOUND,
        ErrorCode.ROLE_IS_SYSTEM, ErrorCode.ROLE_EXCEEDS_USER_TYPE, ErrorCode.ASSIGNMENT_EXISTS,
        AccessErrorCode.USER_SELF_ONLY, AccessErrorCode.TARGET_USER_MORE_PRIVILEGED,
        AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, *GUARDED,
    ),
)
async def create_user_assignment(
        request: Request,
        user_id: Annotated[int, Path(ge=1)],
        data: AssignmentCreate,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_UPDATE]))]
) -> AssignmentResponse:
    """Give the user a tree role at a node of the scope tree: scope {kind: root} or {kind: group | post, id}. The
    role applies to the node and everything below it, posts added later included. A system role is given through
    POST /{user_id}/system-assignments (409 role_is_system here).

    Checked in this order, so that a node outside the caller's scope answers the same 403 whether it exists, is
    archived or not: user.view covering the user (403 user_self_only, as GET /users/{user_id}); user.update covering
    the user and every assignment of the user grantable by the caller (403 target_user_more_privileged); an archived user 404 user_not_found; an unknown or archived role 404
    role_not_found; a system role 409 role_is_system; user.update and every permission of the role held by the
    caller at the node (403 grant_exceeds_own_permissions, missing lists both; a role without permissions still needs
    user.update there); an unknown or archived group or post 404 scope_group_not_found / post_not_found; a role above
    the tree boundary of the user's type 409 role_exceeds_user_type; the same role at the same node 409
    assignment_exists.

    The answer follows GET /{user_id}/assignments: a node the caller may assign at but cannot see comes back hidden,
    scope null and node_visible false.
    """
    target = await _lock_role_then_user(session, user_id, data.role_id, data.scope.node)
    assignment = await create_assignment(session, auth, target, data.role_id, data.scope.node)
    async with unique_violation_as(session, ErrorCode.ASSIGNMENT_EXISTS):
        await session.flush()
    await create_audit_log(
        session,
        AuditEvent.ROLE_ASSIGNMENT_CREATE,
        params={"username": target.username, "role_name": await role_name(session, assignment.role_id),
                "node_name": await node_name(session, assignment.node)},
        scope=assignment.node,
        resource_id=assignment.id,
        user_id=auth.user.id,
        new_values=assignment.model_dump(),
        **client_info(request, auth)
    )
    publish_user_changed(session, target.id, home_scope(target))
    await session.commit()
    (view,) = as_seen_by(auth, target.id, await assignment_views(session, target.id, assignment_id=assignment.id))
    return AssignmentResponse.model_validate(view, from_attributes=True)


@router.delete(
    UserRoutes.USER_ASSIGNMENT_BY_ID.value,
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems(
        ErrorCode.USER_NOT_FOUND, ErrorCode.ASSIGNMENT_NOT_FOUND, ErrorCode.LAST_ASSIGNMENT_REQUIRED,
        ErrorCode.LAST_ADMIN_REQUIRED, ErrorCode.CANNOT_REMOVE_OWN_ADMIN, AccessErrorCode.USER_SELF_ONLY,
        AccessErrorCode.TARGET_USER_MORE_PRIVILEGED, AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, *GUARDED,
    ),
)
async def delete_user_assignment(
        request: Request,
        user_id: Annotated[int, Path(ge=1)],
        assignment_id: Annotated[int, Path(ge=1)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW, Permissions.USER_UPDATE]))]
) -> None:
    """Remove one role assignment of the user (the link row; the role stays). The audit log keeps a full copy of the
    removed row.

    Checked in this order: user.view covering the user (403 user_self_only, as GET /users/{user_id}); user.update
    covering the user and every assignment of the user grantable by the caller (403 target_user_more_privileged); an archived user 404 user_not_found; an assignment that is not this user's
    404 assignment_not_found; user.update and every permission of its role held by the caller at its node (403
    grant_exceeds_own_permissions); the user's last assignment of either kind 409 last_assignment_required (an
    assignment of a live role needs another one of a live role to remain: an assignment of an archived role grants
    nothing; one of an archived role needs any other assignment to remain); the built-in administrator role at the
    root is half of the administrator: removing it from the last effective administrator answers 409
    last_admin_required, and an effective administrator cannot take it from themselves (409 cannot_remove_own_admin).
    An effective administrator is an active, not archived user holding the built-in system_administrator system role
    and administrator at the root, whose user type puts both in effect and, where login requires a client certificate
    (every environment but development), with an active certificate.
    """
    target = await _get_user_or_404(session, user_id, lock="administrators")
    removed = await delete_assignment(session, auth, target, assignment_id)
    removed_node = Node.parse(removed["scope_key"])
    await create_audit_log(
        session,
        AuditEvent.ROLE_ASSIGNMENT_DELETE,
        params={"username": target.username, "role_name": await role_name(session, removed["role_id"]),
                "node_name": await node_name(session, removed_node)},
        scope=removed_node,
        resource_id=assignment_id,
        user_id=auth.user.id,
        old_values=removed,
        **client_info(request, auth)
    )
    publish_user_changed(session, target.id, home_scope(target))
    await session.commit()


# System role assignments: a system role, no node (auth/roles/system_assignments.py has the rules and their order)

@router.get(
    UserRoutes.USER_SYSTEM_ASSIGNMENTS.value,
    responses=problems(ErrorCode.USER_NOT_FOUND, AccessErrorCode.USER_SELF_ONLY, *GUARDED),
)
async def list_user_system_assignments(
        user_id: Annotated[int, Path(ge=1)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW]))]
) -> List[SystemAssignmentResponse]:
    """The system role assignments of a user, by id, those of archived roles included (role.is_deleted: they grant
    nothing until the role is restored). Visibility as GET /{user_id}/assignments: user.view must cover the user (403
    user_self_only otherwise); an archived user only for callers with user.archive covering them (404 otherwise)."""
    target = await _get_user_or_404(session, user_id)
    AccessControlService.check_user_view(auth, target)
    if target.is_deleted and not auth.covers_user(Permissions.USER_ARCHIVE, target):
        raise ApiError(ErrorCode.USER_NOT_FOUND)
    return [SystemAssignmentResponse.model_validate(view, from_attributes=True)
            for view in await system_assignment_views(session, target.id)]


@router.post(
    UserRoutes.USER_SYSTEM_ASSIGNMENTS.value,
    status_code=status.HTTP_201_CREATED,
    responses=problems(
        ErrorCode.USER_NOT_FOUND, ErrorCode.ROLE_NOT_FOUND, ErrorCode.ROLE_IS_TREE, ErrorCode.ROLE_EXCEEDS_USER_TYPE,
        ErrorCode.ASSIGNMENT_EXISTS, AccessErrorCode.USER_SELF_ONLY, AccessErrorCode.TARGET_USER_MORE_PRIVILEGED,
        AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, *GUARDED,
    ),
)
async def create_user_system_assignment(
        request: Request,
        user_id: Annotated[int, Path(ge=1)],
        data: SystemAssignmentCreate,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW], at_root=[Permissions.USER_UPDATE]))]
) -> SystemAssignmentResponse:
    """Give the user a system role: it acts on the whole system, without a node.

    A grant at the root: the route requires user.view, and user.update in effect at the root (403 permission_denied,
    the `at_root` of required), so a brigade administrator neither sees it in GET /auth/route-access nor reaches it.

    Then checked in this order: user.view covering the user (403 user_self_only, as GET /users/{user_id}); user.update
    covering the user and every assignment of the user grantable by the caller (403 target_user_more_privileged); an archived user 404 user_not_found; an unknown or archived role 404
    role_not_found; a tree role 409 role_is_tree (POST /{user_id}/assignments gives those); every permission of the
    role held by the caller at the root (403 grant_exceeds_own_permissions); a role above the system boundary of the
    user's type 409 role_exceeds_user_type; the same role 409 assignment_exists.
    """
    # The administrators' lock first, as every write of role assignments (one lock order, _lock_role_then_user)
    target = await _lock_role_then_user(session, user_id, data.role_id)
    assignment = await create_system_assignment(session, auth, target, data.role_id)
    async with unique_violation_as(session, ErrorCode.ASSIGNMENT_EXISTS):
        await session.flush()
    await create_audit_log(
        session,
        AuditEvent.SYSTEM_ROLE_ASSIGNMENT_CREATE,
        params={"username": target.username, "role_name": await role_name(session, assignment.role_id)},
        resource_id=assignment.id,
        user_id=auth.user.id,
        new_values=assignment.model_dump(),
        **client_info(request, auth)
    )
    publish_user_changed(session, target.id, home_scope(target))
    await session.commit()
    view = next(view for view in await system_assignment_views(session, target.id) if view.id == assignment.id)
    return SystemAssignmentResponse.model_validate(view, from_attributes=True)


@router.delete(
    UserRoutes.USER_SYSTEM_ASSIGNMENT_BY_ID.value,
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems(
        ErrorCode.USER_NOT_FOUND, ErrorCode.ASSIGNMENT_NOT_FOUND, ErrorCode.LAST_ASSIGNMENT_REQUIRED,
        ErrorCode.LAST_ADMIN_REQUIRED, ErrorCode.CANNOT_REMOVE_OWN_ADMIN, AccessErrorCode.USER_SELF_ONLY,
        AccessErrorCode.TARGET_USER_MORE_PRIVILEGED, AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, *GUARDED,
    ),
)
async def delete_user_system_assignment(
        request: Request,
        user_id: Annotated[int, Path(ge=1)],
        assignment_id: Annotated[int, Path(ge=1)],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.USER_VIEW], at_root=[Permissions.USER_UPDATE]))]
) -> None:
    """Remove one system role assignment of the user (the role stays). The audit log keeps a full copy of the
    removed row.

    A grant at the root: the route requires user.view, and user.update in effect at the root (403 permission_denied,
    the `at_root` of required), so a brigade administrator neither sees it in GET /auth/route-access nor reaches it.

    Then checked in this order: user.view covering the user (403 user_self_only, as GET /users/{user_id}); user.update
    covering the user and every assignment of the user grantable by the caller (403 target_user_more_privileged); an archived user 404 user_not_found; a system assignment that is not this
    user's 404 assignment_not_found; every permission of its role held by the caller at the root
    (403 grant_exceeds_own_permissions); the user's last assignment of either kind 409 last_assignment_required; the
    built-in system_administrator role cannot be taken from the last effective administrator (409
    last_admin_required) nor by an effective administrator from themselves (409 cannot_remove_own_admin). An effective
    administrator is an active, not archived user holding the built-in system_administrator system role and
    administrator at the root, whose user type puts both in effect and, where login requires a client certificate
    (every environment but development), with an active certificate.
    """
    target = await _get_user_or_404(session, user_id, lock="administrators")
    removed = await delete_system_assignment(session, auth, target, assignment_id)
    await create_audit_log(
        session,
        AuditEvent.SYSTEM_ROLE_ASSIGNMENT_DELETE,
        params={"username": target.username, "role_name": await role_name(session, removed["role_id"])},
        resource_id=assignment_id,
        user_id=auth.user.id,
        old_values=removed,
        **client_info(request, auth)
    )
    publish_user_changed(session, target.id, home_scope(target))
    await session.commit()
