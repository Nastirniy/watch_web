"""Places of Ukraine: the dictionary of administrative units and settlements (services/places/).

Reading needs only an authenticated user (require() with no permission): the dictionary is public to every logged-in
user and is not scoped, so there is no place.view. Places grant nothing and are not in the scope tree.

The places of the official codifier are loaded by `cli places import` and never edited here (409 place_from_codifier).
A settlement missing from it is added by hand: POST /places needs place.create, a tree permission held at some node
(built-in administrators); a post create or update may add one too (place_text, api/v1/posts.py). Renaming, moving,
archiving, restoring and merging a place added by hand are system permissions (place.update, place.archive).

Nothing is removed: an archived place stays bound to its posts and keeps answering their filters, a new binding to it
is 409 place_archived. Every write and its audit row (place.*) are one transaction with one dictionary.changed event.
Locks: a write that changes a place takes its row first (FOR UPDATE; a merge takes the source and the target in id
order, then the posts bound to the source in id order); a write that only names a place (POST /places under a parent,
binding a post) takes the row shared before anything else, so the two never deadlock.
"""
from datetime import datetime, timezone
from typing import Annotated, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.helpers.audit_helper import client_info
from app.backend.api.v1.models.query.places import PlaceChildrenParams, PlaceFilterParams
from app.backend.api.v1.models.request.places import PlaceCreate, PlaceMerge, PlaceUpdate
from app.backend.api.v1.models.response.places import (
    PlaceEditionResponse,
    PlaceResponse,
    edition_to_response,
    place_to_response,
)
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.require import require
from app.backend.enums.audit import AuditEvent
from app.backend.enums.errors import AccessErrorCode, ErrorCode, FieldErrorCode
from app.backend.enums.events import Dictionary
from app.backend.enums.general import Permissions, PlaceSource
from app.backend.enums.routes import PlaceRoutes
from app.backend.errors.coded import CodedError
from app.backend.errors.openapi import GUARDED, WORKSPACE_PROBLEMS, problems
from app.backend.errors.problems import ApiError, field_problem
from app.backend.filters.place_filter import PlaceFilterService
from app.backend.models.place import Place, PlaceEdition
from app.backend.models.post import Post
from app.backend.services.audit import create_audit_log
from app.backend.services.events import publish_dictionary_changed
from app.backend.services.places.names import clean_place_name, normalise_place_name
from app.backend.services.places.refs import place_refs
from app.backend.services.places.resolve import (
    ancestors_under,
    check_parent,
    create_manual_place,
    lock_place,
    lock_place_for_update,
    manual_key,
    parent_level_ok,
)
from app.backend.utils.db_errors import is_unique_violation_of
from app.backend.utils.row_locks import lock_all, start_write

router = APIRouter(prefix=PlaceRoutes.BASE.value, tags=[PlaceRoutes.tag()])


async def _responses(session: AsyncSession, places: List[Place]) -> List[PlaceResponse]:
    """The answers of a page: one query for the places above them"""
    refs = await place_refs(session, [place.id for place in places])
    return [place_to_response(place, refs) for place in places]


async def _parent_of(session: AsyncSession, parent_id: Optional[int]) -> Optional[Place]:
    """The parent of a new or moved place (the caller holds it locked shared): live and a hromada or a raion"""
    try:
        parent = await check_parent(session, parent_id)
    except CodedError as exc:
        raise ApiError.from_coded(exc) from exc
    if not parent_level_ok(parent):
        raise field_problem(FieldErrorCode.PLACE_PARENT_LEVEL, ("body", "parent_id"))
    return parent


async def _manual_place_for_update(session: AsyncSession, place_id: int, first: bool = True) -> Place:
    """The place locked FOR UPDATE as the first statement of the write: unknown 404 place_not_found, one of the
    codifier 409 place_from_codifier (answered before the state: an archived place of the codifier is still not ours)"""
    place = await lock_place_for_update(session, place_id, first=first)
    if place is None:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
    if place.source != PlaceSource.MANUAL.value:
        raise ApiError(ErrorCode.PLACE_FROM_CODIFIER)
    return place


@router.get(
    PlaceRoutes.ROOT.value,
    responses=problems(AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *WORKSPACE_PROBLEMS),
)
async def list_places(
        filters: Annotated[PlaceFilterParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require())],
) -> List[PlaceResponse]:
    """Search the places: q (at least 2 characters) matches the name as a prefix first, then anywhere, settlements
    before hromadas, raions and oblasts; level, category, parent_id (the children) and place_ids (these places and
    everything under them) narrow it, never an error. Every place carries the names above it (path). Archived places
    only with include_deleted (requires place.archive)."""
    AccessControlService.check_include_deleted(auth, filters, Permissions.PLACE_ARCHIVE)
    query = PlaceFilterService.apply_filters(select(Place), filters)
    return await _responses(session, list((await session.exec(query)).all()))


@router.post(
    PlaceRoutes.ROOT.value,
    status_code=201,
    responses=problems(ErrorCode.PLACE_NOT_FOUND, ErrorCode.PLACE_ARCHIVED, ErrorCode.PLACE_NAME_TAKEN, *GUARDED),
)
async def create_place(
        request: Request,
        data: PlaceCreate,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.PLACE_CREATE]))],
) -> PlaceResponse:
    """Add a settlement that the codifier does not have, under a hromada or a raion (422 place_parent_level) or with
    no parent. place.create must be held at some node (the built-in administrators). A name that exists under the
    parent: 409 place_name_taken (archived: place_archived: restore it)."""
    user_id = auth.user.id
    try:
        if data.parent_id is not None:
            # The parent is locked shared as the first statement: its archive or merge waits for this create
            archived = await lock_place(session, data.parent_id, first=True)
            if archived is None:
                raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=data.parent_id)
        parent = await _parent_of(session, data.parent_id)
        place = await create_manual_place(session, data.name, parent, user_id)
    except CodedError as exc:
        raise ApiError.from_coded(exc) from exc
    if data.latitude is not None:
        place.latitude, place.longitude = data.latitude, data.longitude
    await create_audit_log(
        session, AuditEvent.PLACE_CREATE, resource_id=place.id,
        params={"place_name": place.name, "parent_id": place.parent_id, "via": "api"},
        user_id=user_id, new_values=place.model_dump(), **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.PLACES)
    await session.commit()
    await session.refresh(place)
    return (await _responses(session, [place]))[0]


@router.get(PlaceRoutes.EDITIONS.value, responses=problems(AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *WORKSPACE_PROBLEMS))
async def list_editions(
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require())],
) -> List[PlaceEditionResponse]:
    """The editions of the codifier loaded so far, the latest first (cli places import); a load left half done shows
    with loaded_at null"""
    rows = (await session.exec(select(PlaceEdition).order_by(col(PlaceEdition.id).desc()))).all()
    return [edition_to_response(row) for row in rows]


@router.get(PlaceRoutes.PLACE_BY_ID.value, responses=problems(ErrorCode.PLACE_NOT_FOUND, *WORKSPACE_PROBLEMS))
async def get_place(
        place_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require())],
) -> PlaceResponse:
    """A place with the names above it. An archived place is answered too (is_deleted true): the posts bound to it keep it."""
    place = (await session.exec(select(Place).where(col(Place.id) == place_id))).first()
    if place is None:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
    return (await _responses(session, [place]))[0]


@router.get(
    PlaceRoutes.PLACE_CHILDREN.value,
    responses=problems(ErrorCode.PLACE_NOT_FOUND, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *WORKSPACE_PROBLEMS),
)
async def list_children(
        place_id: int,
        filters: Annotated[PlaceChildrenParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require())],
) -> List[PlaceResponse]:
    """The places directly under a place, by name; archived ones only with include_deleted (requires place.archive)"""
    AccessControlService.check_include_deleted(auth, filters, Permissions.PLACE_ARCHIVE)
    if (await session.exec(select(Place.id).where(col(Place.id) == place_id))).first() is None:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
    criteria = PlaceFilterService.CRITERIA(
        page=filters.page, page_size=filters.page_size, sort_by=filters.sort_by or "name",
        sort_order=filters.sort_order, parent_id=place_id, include_deleted=filters.include_deleted)
    query = PlaceFilterService.apply_filters(select(Place), criteria)
    return await _responses(session, list((await session.exec(query)).all()))


@router.patch(
    PlaceRoutes.PLACE_BY_ID.value,
    responses=problems(
        ErrorCode.PLACE_NOT_FOUND, ErrorCode.PLACE_FROM_CODIFIER, ErrorCode.PLACE_ARCHIVED, ErrorCode.PLACE_NAME_TAKEN,
        *GUARDED,
    ),
)
async def update_place(
        request: Request,
        place_id: int,
        data: PlaceUpdate,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.PLACE_UPDATE]))],
) -> PlaceResponse:
    """Rename or move a place added by hand, or set its coordinates (only the fields sent change). A place of the
    codifier: 409 place_from_codifier. Archived: 404 place_not_found. The posts bound to it show the new name at
    once."""
    user_id = auth.user.id
    sent = data.model_fields_set
    # Place rows are taken in id order by every writer (the merge locks both ends that way): a new parent with a lower
    # id than the place is locked (shared) before the place, a higher one after it
    if "parent_id" in sent and data.parent_id is not None and data.parent_id < place_id:
        parent_row = await lock_place(session, data.parent_id, first=True)
        place = await _manual_place_for_update(session, place_id, first=False)
        if parent_row is None:
            raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=data.parent_id)
    else:
        place = await _manual_place_for_update(session, place_id)
    if place.is_deleted:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
    old_values = place.model_dump()
    try:
        parent_id = place.parent_id
        ancestors = (place.oblast_id, place.raion_id, place.hromada_id, place.settlement_id)
        if "parent_id" in sent and data.parent_id != place.parent_id:
            if data.parent_id is not None:
                if await lock_place(session, data.parent_id) is None:
                    raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=data.parent_id)
            parent = await _parent_of(session, data.parent_id)
            parent_id, ancestors = data.parent_id, ancestors_under(parent)
        name = clean_place_name(data.name) if "name" in sent and data.name is not None else place.name
        name_search = normalise_place_name(name)
        key = manual_key(parent_id, name_search)
        if key != place.manual_key:
            # Read before anything is assigned: an assigned key would be flushed by this very query
            await _check_key_free(session, place.id, key)
    except CodedError as exc:
        raise ApiError.from_coded(exc) from exc
    place.parent_id = parent_id
    place.oblast_id, place.raion_id, place.hromada_id, place.settlement_id = ancestors
    place.name, place.name_search, place.manual_key = name, name_search, key
    if {"latitude", "longitude"} <= sent:
        place.latitude, place.longitude = data.latitude, data.longitude
    place.updated_at = datetime.now(timezone.utc)
    session.add(place)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Two requests passed the check of the key: the unique index of manual_key stops the second
        await session.rollback()
        if not is_unique_violation_of(exc, "places", "uq_places_manual_key"):
            raise
        raise ApiError(ErrorCode.PLACE_NAME_TAKEN) from exc
    await create_audit_log(
        session, AuditEvent.PLACE_UPDATE, resource_id=place.id, params={"place_name": place.name},
        user_id=user_id, old_values=old_values, new_values=place.model_dump(), **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.PLACES)
    await session.commit()
    await session.refresh(place)
    return (await _responses(session, [place]))[0]


async def _check_key_free(session: AsyncSession, place_id: int, key: str) -> None:
    """No other place added by hand has the key (a rename or a move into a name that exists): 409 place_name_taken"""
    other = (await session.exec(select(Place.id).where(col(Place.manual_key) == key,
                                                       col(Place.id) != place_id))).first()
    if other is not None:
        raise CodedError(ErrorCode.PLACE_NAME_TAKEN, place_id=other)


async def _set_archived(request: Request, session: AsyncSession, auth: AuthContext, place_id: int,
                        archived: bool) -> PlaceResponse:
    user_id = auth.user.id
    place = await _manual_place_for_update(session, place_id)
    if archived and place.is_deleted:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
    if not archived and not place.is_deleted:
        raise ApiError(ErrorCode.PLACE_NOT_ARCHIVED)
    old_values = place.model_dump()
    place.is_deleted = archived
    place.updated_at = datetime.now(timezone.utc)
    session.add(place)
    await create_audit_log(
        session, AuditEvent.PLACE_ARCHIVE if archived else AuditEvent.PLACE_RESTORE, resource_id=place.id,
        params={"place_name": place.name}, user_id=user_id, old_values=old_values, new_values=place.model_dump(),
        **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.PLACES)
    await session.commit()
    await session.refresh(place)
    return (await _responses(session, [place]))[0]


@router.post(
    PlaceRoutes.PLACE_ARCHIVE.value,
    responses=problems(ErrorCode.PLACE_NOT_FOUND, ErrorCode.PLACE_FROM_CODIFIER, *GUARDED),
)
async def archive_place(
        request: Request,
        place_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.PLACE_ARCHIVE]))],
) -> PlaceResponse:
    """Archive a place added by hand (is_deleted=true). The posts bound to it stay bound and keep answering their
    filters; a new binding to it is 409 place_archived. A place of the codifier: 409 place_from_codifier (a new
    edition archives those). Already archived or unknown: 404. Undo with POST /{place_id}/restore."""
    return await _set_archived(request, session, auth, place_id, archived=True)


@router.post(
    PlaceRoutes.PLACE_RESTORE.value,
    responses=problems(ErrorCode.PLACE_NOT_FOUND, ErrorCode.PLACE_FROM_CODIFIER, ErrorCode.PLACE_NOT_ARCHIVED, *GUARDED),
)
async def restore_place(
        request: Request,
        place_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.PLACE_ARCHIVE]))],
) -> PlaceResponse:
    """Restore an archived place added by hand (is_deleted=false). Not archived: 409 place_not_archived."""
    return await _set_archived(request, session, auth, place_id, archived=False)


@router.post(
    PlaceRoutes.PLACE_MERGE.value,
    responses=problems(
        ErrorCode.PLACE_NOT_FOUND, ErrorCode.PLACE_FROM_CODIFIER, ErrorCode.PLACE_ARCHIVED,
        ErrorCode.PLACE_MERGE_TARGET, *GUARDED,
    ),
)
async def merge_place(
        request: Request,
        place_id: int,
        data: PlaceMerge,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.PLACE_UPDATE]))],
) -> PlaceResponse:
    """Merge a place added by hand into another place: the posts bound to it are bound to target_id and the place is
    archived (the answer is the target). The target is live (409 place_archived) and another place (409
    place_merge_target); a source of the codifier is 409 place_from_codifier. The audit row lists the moved posts.
    The two places are locked in id order, then the posts bound to the source in id order, so a bind or an archive of
    either waits and sees the merge whole."""
    user_id = auth.user.id
    if data.target_id == place_id:
        raise ApiError(ErrorCode.PLACE_MERGE_TARGET)
    await start_write(session)
    rows: Dict[int, Place] = {place.id: place for place in await lock_all(
        session, select(Place).where(col(Place.id).in_([place_id, data.target_id])).order_by(col(Place.id)))}
    source, target = rows.get(place_id), rows.get(data.target_id)
    if source is None:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
    if source.source != PlaceSource.MANUAL.value:
        raise ApiError(ErrorCode.PLACE_FROM_CODIFIER)
    if source.is_deleted:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=place_id)
    if target is None:
        raise ApiError(ErrorCode.PLACE_NOT_FOUND, place_id=data.target_id)
    if target.is_deleted:
        raise ApiError(ErrorCode.PLACE_ARCHIVED, place_id=data.target_id)
    post_ids = [row for row in await lock_all(
        session, select(Post.id).where(col(Post.place_id) == place_id).order_by(col(Post.id)))]
    old_values = source.model_dump()
    if post_ids:
        await session.exec(update(Post).where(col(Post.id).in_(post_ids))
                           .values(place_id=target.id, updated_at=datetime.now(timezone.utc))
                           .execution_options(synchronize_session=False))
    source.is_deleted = True
    source.updated_at = datetime.now(timezone.utc)
    session.add(source)
    await create_audit_log(
        session, AuditEvent.PLACE_MERGE, resource_id=source.id,
        params={"place_name": source.name, "target_id": target.id, "target_name": target.name,
                "moved_post_ids": post_ids},
        user_id=user_id, old_values=old_values, new_values=source.model_dump(), **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.PLACES)
    await session.commit()
    await session.refresh(target)
    return (await _responses(session, [target]))[0]
