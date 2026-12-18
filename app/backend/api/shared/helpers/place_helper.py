"""The place of a post in a route: what the request named, the 403, the locks and the manual place.

The routes that bind a post (POST /posts, PUT /posts/{id}) take the three place fields out of the request first (they
are no Post attributes: they never reach the row or the move check) and call these in this order:

1. place_target: lookup only, no write, before anything is locked and before the move is decided;
2. check_place_create, when the target creates a place: the 403 of a caller without place.create where the post is;
3. lock_target: the place row (or the parent of the place to create) locked shared by id, BEFORE the lock of the post
   (the write's first statement; a merge, an archive or an edit of the place waits for it);
4. place_for_write: after every other check, the manual place is created (flushed in the route's transaction) and its
   id is what the post stores. A concurrent request that created the same name first makes the unique index refuse
   the row (CodedError place_name_taken after the rollback the route does): the route runs the whole write again once
   and the lookup then finds the first.
"""
from dataclasses import dataclass
from typing import Optional

from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import Node
from app.backend.enums.errors import ErrorCode, FieldErrorCode
from app.backend.enums.general import Permissions
from app.backend.errors.coded import CodedError
from app.backend.errors.problems import ApiError, field_problem
from app.backend.models.place import Place
from app.backend.services.places.resolve import (
    candidates_of,
    check_parent,
    create_manual_place,
    find_place,
    lock_place,
    parent_level_ok,
    place_state,
)


@dataclass(frozen=True)
class PlaceTarget:
    """What a request names: an existing place (place_id), or a text nothing matched (create_text, under parent_id)"""
    place_id: Optional[int] = None
    create_text: Optional[str] = None
    parent_id: Optional[int] = None

    @property
    def creates(self) -> bool:
        return self.create_text is not None


@dataclass(frozen=True)
class LockedTarget:
    """What lock_target found under its lock: started (a row is locked, the write has begun) and archived (the place
    to bind is archived: the route decides, a post keeps the archived place it has)"""
    started: bool
    archived: bool


async def place_target(session: AsyncSession, place_id: Optional[int], place_text: Optional[str],
                       place_parent_id: Optional[int]) -> Optional[PlaceTarget]:
    """The place a request names, by lookup only; None when it names none. 404 place_not_found for an unknown id,
    409 place_ambiguous with the candidates for a text that several live places carry."""
    if place_id is not None:
        if await place_state(session, place_id) is None:
            raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
        return PlaceTarget(place_id=place_id)
    if place_text is None:
        return None
    match = await find_place(session, place_text, place_parent_id)
    if match.single is not None:
        return PlaceTarget(place_id=match.single)
    if match.place_ids:
        raise ApiError(ErrorCode.PLACE_AMBIGUOUS, candidates=await candidates_of(session, match.place_ids))
    return PlaceTarget(create_text=place_text, parent_id=place_parent_id)


def check_place_create(auth: AuthContext, target: PlaceTarget, node: Node, action: str) -> None:
    """A text nothing matched creates a place: place.create must cover the node the post is created at or sits at
    (403 permission_required_for_action), before anything is locked or written"""
    if target.creates:
        AccessControlService.check_covers(auth, Permissions.PLACE_CREATE, node, action)


async def lock_target(session: AsyncSession, target: Optional[PlaceTarget]) -> LockedTarget:
    """The first statement of the write when a place is named: its row locked shared (the parent's, to create a place),
    read again under the lock: gone is 404 place_not_found, an archived parent is 409 place_archived and a place to
    bind is reported archived. No target: nothing is locked and the write has not begun."""
    if target is None:
        return LockedTarget(started=False, archived=False)
    locked_id = target.place_id if target.place_id is not None else target.parent_id
    if locked_id is None:
        return LockedTarget(started=False, archived=False)
    archived = await lock_place(session, locked_id, first=True)
    if archived is None:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=locked_id)
    if archived and target.creates:
        raise ApiError(ErrorCode.PLACE_ARCHIVED, place_id=locked_id)
    return LockedTarget(started=True, archived=archived)


async def place_for_write(session: AsyncSession, target: PlaceTarget, actor_id: int) -> tuple[int, Optional[Place]]:
    """The id the post stores and, when the target creates one, the new manual place (flushed, not committed). The
    parent of a new place is a hromada or a raion (422 place_parent_level)."""
    if not target.creates or target.create_text is None:
        if target.place_id is None:
            raise RuntimeError("unreachable: a target names a place or a text")
        return target.place_id, None
    try:
        parent = await check_parent(session, target.parent_id)
    except CodedError as exc:
        raise ApiError.from_coded(exc) from exc
    if not parent_level_ok(parent):
        raise field_problem(FieldErrorCode.PLACE_PARENT_LEVEL, ("body", "place_parent_id"))
    try:
        place = await create_manual_place(session, target.create_text, parent, actor_id)
    except CodedError as exc:
        if exc.code is ErrorCode.PLACE_NAME_TAKEN:
            raise
        raise ApiError.from_coded(exc) from exc
    return place.id, place
