from dataclasses import dataclass, replace
from typing import Annotated, Optional

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from loguru import logger
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.access_errors import access_denied, workspace_access_denied
from app.backend.auth.context import AuthContext, load_auth_context
from app.backend.auth.presence import should_touch
from app.backend.auth.scope import Node
from app.backend.auth.service import AuthService
from app.backend.auth.sessions import TouchResult, certificate_matches, live_session, touch_session
from app.backend.auth.workspaces import can_open
from app.backend.database import get_session
from app.backend.enums.errors import AccessErrorCode, AuthErrorCode, FieldErrorCode
from app.backend.enums.general import ActivityHint, WorkspaceMode
from app.backend.errors.problems import ApiError, field_problem
from app.backend.models.audit import AuditLog
from app.backend.models.user import User
from app.backend.utils.text import fit_column

security = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class TokenClaims:
    user_id: int
    session_id: str
    expires_at: float       # exp of the access token (POSIX seconds): the stream of events closes at it


async def get_token_claims(
        credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)],
) -> TokenClaims:
    """The verified access token of the request (FastAPI caches it per request)"""
    if not credentials:
        logger.warning("Authentication failed: No credentials provided")
        raise ApiError(AuthErrorCode.CREDENTIALS_REQUIRED)
    payload = AuthService.verify_token(credentials.credentials, token_type="access")
    if payload is None:
        raise ApiError(AuthErrorCode.INVALID_TOKEN)
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("Authentication failed: no valid user id in the token")
        raise ApiError(AuthErrorCode.INVALID_TOKEN) from exc
    # The login binds every token to its session (sid); a token without one would skip the session checks
    session_id = payload.get("sid")
    if not session_id or not isinstance(session_id, str):
        logger.warning(f"Authentication failed: the token names no session, user_id={user_id}")
        raise ApiError(AuthErrorCode.INVALID_TOKEN)
    expires_at = payload.get("exp")
    if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
        logger.warning(f"Authentication failed: the token has no expiry, user_id={user_id}")
        raise ApiError(AuthErrorCode.INVALID_TOKEN)
    return TokenClaims(user_id=user_id, session_id=session_id, expires_at=float(expires_at))


async def get_current_user(
        request: Request,
        claims: Annotated[TokenClaims, Depends(get_token_claims)],
        session: Annotated[AsyncSession, Depends(get_session)],
        # Set by nginx from the verified client certificate (nginx-proxy.conf), never by the client
        x_ssl_client_fingerprint: Annotated[Optional[str], Header(include_in_schema=False)] = None,
        # A request the user did not cause (API.md, "Background requests"): every check, no touch
        x_activity: Annotated[Optional[str], Header(include_in_schema=False)] = None,
) -> User:
    """The authenticated user of the request; the request counts as activity unless it says X-Activity: background"""
    return await _authenticate(request, claims, session, x_ssl_client_fingerprint,
                               touch=x_activity != ActivityHint.BACKGROUND.value)


async def get_stream_user(
        request: Request,
        claims: Annotated[TokenClaims, Depends(get_token_claims)],
        session: Annotated[AsyncSession, Depends(get_session)],
        x_ssl_client_fingerprint: Annotated[Optional[str], Header(include_in_schema=False)] = None,
) -> User:
    """get_current_user for the stream of events: the same checks, never a touch. A stream is not activity"""
    return await _authenticate(request, claims, session, x_ssl_client_fingerprint, touch=False)


async def _authenticate(request: Request, claims: TokenClaims, session: AsyncSession,
                        x_ssl_client_fingerprint: Optional[str], touch: bool) -> User:
    """Account, session, certificate binding; touch: the request moves the end of the session (activity)"""
    user_id = claims.user_id
    session_id = claims.session_id

    # Account status first (_refuse_inactive_account)
    result = await session.exec(select(User).where(col(User.id) == user_id))
    user = result.first()

    if not user:
        logger.warning(f"User not found in database: user_id={user_id}")
        raise ApiError(AuthErrorCode.ACCOUNT_NOT_FOUND)
    await _refuse_inactive_account(session, user)

    # The session of the token must be live (not ended, used within the idle timeout) and, when it was opened
    # with a client certificate, bound to an active certificate of the user and presented with that certificate
    user_session = await live_session(session, session_id, user_id)
    if user_session is None:
        raise ApiError(AuthErrorCode.SESSION_EXPIRED)
    if await AuthService.end_session_of_revoked_certificate(session, user_session, user):
        raise ApiError(AuthErrorCode.TOKEN_CERTIFICATE_MISMATCH)
    if not await certificate_matches(user_session, x_ssl_client_fingerprint):
        logger.warning(f"Token presented with another client certificate: session_id={session_id}, user_id={user_id}")
        await AuthService.record_certificate_mismatch(
            session, user_session, user, "access",
            ip_address=request.client.host if request.client else None,
            user_agent=fit_column(AuditLog.user_agent, request.headers.get("user-agent")),
            request_url=fit_column(AuditLog.request_url, str(request.url)),
        )
        raise ApiError(AuthErrorCode.TOKEN_CERTIFICATE_MISMATCH)
    if touch and should_touch(user_session.last_activity) and \
            await touch_session(session, user_session) is TouchResult.ENDED:
        # Activity moves the end of the session (and feeds presence), at most once per touch interval; a write of
        # its own, so parallel requests of the session never answer 1020 (auth/sessions.py touch_session). The touch
        # waited for an administrator who ended the session (an end of the user's sessions, a deactivation, an
        # archive, a certificate revocation): the request answers what the next one of the session would, the
        # account first (account_deactivated / account_deleted), else session_expired whatever ended it
        await _refuse_inactive_account(session, await _committed_user(session, user_id))
        logger.warning(f"Session ended while its touch waited: session_id={session_id}, user_id={user_id}, "
                       f"revoke_cause={user_session.revoke_cause}")
        raise ApiError(AuthErrorCode.SESSION_EXPIRED)

    logger.debug(f"User authenticated: user_id={user_id}, username={user.username}")
    return user


async def _committed_user(session: AsyncSession, user_id: int) -> User:
    """The user row as committed now (a statement after the touch's commit: a new read view on MariaDB)"""
    user = (await session.exec(
        select(User).where(col(User.id) == user_id).execution_options(populate_existing=True))).first()
    if user is None:
        raise ApiError(AuthErrorCode.ACCOUNT_NOT_FOUND)
    return user


async def _refuse_inactive_account(session: AsyncSession, user: User) -> None:
    """A deactivated or archived account is refused whatever the state of its sessions, and any session of it still
    live is ended here, so the token stops working even when the flag was changed outside the API. The flags are
    checked again on the locked row (expire_sessions_of_inactive_user) and read again after its commit: an account
    reactivated since the request read it is let through, the request goes on as for an active user."""
    if not user.is_deleted and user.is_active:
        return
    user_id, username = user.id, user.username
    ended = await AuthService.expire_sessions_of_inactive_user(session, user_id)
    user = await _committed_user(session, user_id)
    if not user.is_deleted and user.is_active:
        logger.info(f"Account reactivated before its sessions were ended: user_id={user_id}")
        return
    if user.is_deleted:
        logger.warning(f"Deleted user attempted to authenticate: user_id={user_id}, username={username}, sessions ended={ended}")
        raise ApiError(AuthErrorCode.ACCOUNT_DELETED)
    logger.warning(f"Deactivated user attempted to authenticate: user_id={user_id}, username={username}, sessions ended={ended}")
    raise ApiError(AuthErrorCode.ACCOUNT_DEACTIVATED)


WORKSPACE_HEADER = "X-Workspace"
WORKSPACE_MODE_HEADER = "X-Workspace-Mode"
#: openapi_extra of a route that is a read although its method is not (a POST that writes nothing but an audit row):
#: view mode lets it through
WORKSPACE_READ = "x-workspace-read"
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def with_workspace(auth: AuthContext, request: Request, key: Optional[str], mode: Optional[str]) -> AuthContext:
    """The context with the workspace the headers name, checked: both values well formed (422, `location: header`), the
    view mode with a workspace (422), the node one the caller can open (403, one body whatever the reason: can_open
    reads only the grants and the tree, so an unknown and a foreign node take the same path), and in view mode a request
    that is no read refused (403) before any handler code runs. Without either header the context is returned as it
    is. The workspace grants and filters nothing."""
    node: Optional[Node] = None
    if key is not None:
        try:
            node = Node.parse(key)
        except ValueError as exc:
            raise field_problem(FieldErrorCode.WORKSPACE_INVALID, ("header", WORKSPACE_HEADER)) from exc
    try:
        workspace_mode = WorkspaceMode(mode) if mode is not None else WorkspaceMode.WORK
    except ValueError as exc:
        raise field_problem(FieldErrorCode.WORKSPACE_MODE_INVALID, ("header", WORKSPACE_MODE_HEADER)) from exc
    if workspace_mode is WorkspaceMode.VIEW and node is None:
        raise field_problem(FieldErrorCode.WORKSPACE_REQUIRED, ("header", WORKSPACE_HEADER))
    if node is None:
        return auth
    if not can_open(auth, node):
        raise workspace_access_denied()
    if workspace_mode is WorkspaceMode.VIEW and request.method not in _READ_METHODS:
        route = request.scope.get("route")
        if not (getattr(route, "openapi_extra", None) or {}).get(WORKSPACE_READ):
            raise access_denied(AccessErrorCode.WORKSPACE_READ_ONLY)
    return replace(auth, workspace=node, workspace_mode=workspace_mode)


async def get_auth_context(
        claims: Annotated[TokenClaims, Depends(get_token_claims)],
        current_user: Annotated[User, Depends(get_current_user)],
        session: Annotated[AsyncSession, Depends(get_session)],
        request: Request,
        workspace: Annotated[Optional[str], Header(
            alias=WORKSPACE_HEADER,
            description="The node the client works in: root, g:<id> or p:<id>. Grants and filters nothing; it is "
                        "checked against the caller's own permissions (403 workspace_access_denied, one body for "
                        "every reason) and recorded in the audit rows of the request. Ignored by login, refresh "
                        "and the event stream")] = None,
        workspace_mode: Annotated[Optional[str], Header(
            alias=WORKSPACE_MODE_HEADER,
            description="work (default) or view. In view mode, which needs X-Workspace, a request that changes data is "
                        "refused with 403 workspace_read_only unless its operation carries x-workspace-read",
            json_schema_extra={"enum": [mode.value for mode in WorkspaceMode]})] = None,
) -> AuthContext:
    """Authenticated user plus permissions, roles, post scope and the session of the token, loaded once per request,
    with the workspace of the X-Workspace / X-Workspace-Mode headers (with_workspace)"""
    auth = await load_auth_context(session, current_user, session_id=claims.session_id)
    return with_workspace(auth, request, workspace, workspace_mode)


async def get_stream_auth_context(
        claims: Annotated[TokenClaims, Depends(get_token_claims)],
        current_user: Annotated[User, Depends(get_stream_user)],
        session: Annotated[AsyncSession, Depends(get_session)]
) -> AuthContext:
    """get_auth_context over get_stream_user: the stream of events, no touch"""
    return await load_auth_context(session, current_user, session_id=claims.session_id)
