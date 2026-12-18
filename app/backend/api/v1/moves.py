"""Queued moves: a move of a post, a scope group or a brigade that waits for the uploads below it.

A move is made on its own resource (PUT /posts/{id}, PATCH /scope-groups/{id}, PATCH /brigades/{id}); these routes follow
and cancel the operation it left. Who sees it: the permissions a move needs, in effect at the node, or the user who
asked (they must learn how it ended, whatever they lost meanwhile). Anyone else gets 404 like an unknown id.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from loguru import logger
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.helpers.audit_helper import client_info
from app.backend.api.shared.helpers.scope.moves import run_due_move
from app.backend.api.v1.models.response.moves import MoveResponse, move_response
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.access_errors import access_denied
from app.backend.auth.context import AuthContext
from app.backend.auth.require import Require, require
from app.backend.auth.tree.move_access import check_could_move, view_requirements
from app.backend.auth.tree.scope import Node
from app.backend.enums.errors import AccessErrorCode, ErrorCode
from app.backend.enums.general import MoveNodeKind, MoveStatus, WorkspaceMode
from app.backend.enums.routes import MoveRoutes
from app.backend.errors.coded import CodedError
from app.backend.errors.openapi import WORKSPACE_PROBLEMS, problems
from app.backend.errors.problems import ApiError
from app.backend.models.pending_move import PendingMove
from app.backend.services.moves import pending as moves
from app.backend.services.moves.queue import node_of

router = APIRouter(prefix=MoveRoutes.BASE.value, tags=[MoveRoutes.tag()])


def _denied(exc: CodedError) -> ApiError:
    """The 403 of check_could_move, raised through access_denied (auth/access_errors.py) with the same body"""
    if not isinstance(exc.code, AccessErrorCode):
        raise RuntimeError("unreachable: check_could_move raises access errors only")
    params = dict(exc.params)
    required = params.pop("required", None)
    missing = params.pop("missing", ())
    return access_denied(exc.code, required=Require.of(**required) if required is not None else None,
                         missing=missing, **params)


def _holds_view(auth: AuthContext, move: PendingMove) -> bool:
    return all(auth.covers(permission, node_of(move)) for permission in view_requirements(MoveNodeKind(move.node_kind)))


def _target_shown(auth: AuthContext, move: PendingMove) -> bool:
    """A holder at the post alone reads the move of the post, not the unit it goes to; the user who asked named it"""
    return move.requested_by == auth.user.id or move.target_group_id is None or AccessControlService.node_visible(
        auth, Node.group(move.target_group_id))


async def _visible_move(session: AsyncSession, auth: AuthContext, move_id: int) -> PendingMove:
    move = await moves.get_move(session, move_id)
    if move is None or not (move.requested_by == auth.user.id or _holds_view(auth, move)):
        raise ApiError(ErrorCode.MOVE_NOT_FOUND)
    return move


@router.get(MoveRoutes.MOVE_BY_ID.value, responses=problems(ErrorCode.MOVE_NOT_FOUND, *WORKSPACE_PROBLEMS))
async def get_move(
        move_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require())],
) -> MoveResponse:
    """The state of a move: status (waiting, done, cancelled, failed), node, target, requested_at, waiting_seconds,
    and while it waits the uploads below the node: per upload upload_id, post_id, received_bytes, total_bytes,
    last_chunk_at, holding (false: silent for moves.upload_stale_seconds, it no longer keeps the move waiting and is
    left alone). A move nothing holds any more runs now, before this answers. A failed move carries the problem code
    that refused it in error (the permission checks run again when it runs); nothing moved then.

    Needs the permissions a move of the node needs in effect at the node (post.view and post.update for a post; for a
    group also scope_group.view and scope_group.update). The user who asked may always read their move, without the
    uploads once they lost those. Anyone else, and an unknown id: 404 move_not_found. The target is shown to the user
    who asked and to readers who see that group (scope_group.view); for anyone else target_group_id is null and
    target_visible false."""
    move = await _visible_move(session, auth, move_id)
    # view mode only looks: a move that is due is left to a request that may make it (X-Workspace-Mode, API.md)
    if (move.status == MoveStatus.WAITING.value and auth.workspace_mode is not WorkspaceMode.VIEW
            and await run_due_move(session, move_id)):
        reread = await moves.get_move(session, move_id)
        if reread is None:
            raise RuntimeError(f"unreachable: move {move_id}, found above, is gone (pending_moves rows are never deleted)")
        move = reread
    return move_response(await moves.view_of(session, move, auth.tree, with_uploads=_holds_view(auth, move),
                                             show_target=_target_shown(auth, move)))


@router.post(
    MoveRoutes.MOVE_CANCEL.value,
    responses=problems(
        ErrorCode.MOVE_NOT_FOUND, ErrorCode.MOVE_NOT_WAITING, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION,
        AccessErrorCode.GRANT_EXCEEDS_OWN_PERMISSIONS, *WORKSPACE_PROBLEMS
    ),
)
async def cancel_move(
        request: Request,
        move_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require())],
) -> MoveResponse:
    """Cancel a waiting move: nothing moves, new uploads below the node are accepted at once, running uploads go on
    undisturbed. The user who asked, or anyone who could make the same move now, for a caller who sees the move: the
    permissions of the move covering where the node sits and where it goes (otherwise 403
    permission_required_for_action, action cancel_move), and what the destination would put in effect at the node
    granted by the caller there (otherwise 403 grant_exceeds_own_permissions with missing), as making the move asks.
    A move that has ended: 409 move_not_waiting with move_status. Visibility as GET /moves/{move_id}: 404
    move_not_found."""
    move = await _visible_move(session, auth, move_id)
    if move.requested_by != auth.user.id:
        old, new = moves.locations(auth.tree, move)
        try:
            await check_could_move(session, auth, MoveNodeKind(move.node_kind), old, new, node_of(move), "cancel_move")
        except CodedError as exc:
            logger.warning(f"User {auth.user.username} may not cancel move {move_id}: {exc.code.value}")
            raise _denied(exc) from exc
    try:
        move = await moves.cancel(session, move_id, auth.user.id, client_info(request, auth))
    except CodedError as exc:
        raise ApiError.from_coded(exc) from exc
    return move_response(await moves.view_of(session, move, auth.tree, with_uploads=False,
                                             show_target=_target_shown(auth, move)))
