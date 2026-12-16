import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import AbstractSet, Annotated, Dict, Iterator, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import Response, StreamingResponse
from loguru import logger
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import selectinload
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.helpers.audit_helper import client_info
from app.backend.api.shared.helpers.observation_helper import (
    disappeared_duration,
    ensure_other_active_frequency,
    frequency_audit_values,
    frequency_rows,
    get_frequency_or_404,
    get_observation_for_write,
    observation_audit_values,
)
from app.backend.api.shared.helpers.post_helper import ensure_post_not_archived, refuse_archived_post
from app.backend.api.shared.helpers.scope_filter_helper import narrow_data_filters
from app.backend.api.shared.helpers.upload_helper import cancel_pending_uploads, remove_cancelled_parts
from app.backend.api.shared.openapi_docs import file_response, with_headers
from app.backend.api.v1.models.query.observations import ObservationFilterParams, ObservationFrequencyListParams
from app.backend.api.v1.models.request.observations import (
    IDEMPOTENCY_KEY,
    IDEMPOTENCY_KEY_DESCRIPTION,
    ObservationCreate,
    ObservationDisappeared,
    ObservationFrequencyCreate,
    ObservationFrequencyUpdate,
    ObservationReportParams,
    ObservationUpdate,
    default_frequency_center,
)
from app.backend.api.v1.models.response.media import FILE_SAFETY_HEADERS, disposition_header
from app.backend.api.v1.models.response.observations import (
    CREATE_OBSERVATION_HEADERS,
    IDEMPOTENCY_REPLAYED,
    MessageResponse,
    ObservationFrequencyResponse,
    ObservationWithMedia,
    ReportTypeChoice,
    observations_to_response,
)
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.dependencies import WORKSPACE_READ
from app.backend.auth.require import require
from app.backend.auth.scope import ROOT, Node
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.enums.errors import AccessErrorCode, ErrorCode, FieldErrorCode
from app.backend.enums.events import ObservationChange
from app.backend.enums.general import ObservationReportType, ObservationStatus, Permissions, ScopeGroupKind
from app.backend.enums.media_types import ContentType, Disposition
from app.backend.enums.routes import ObservationRoutes
from app.backend.errors.coded import CodedError
from app.backend.errors.openapi import GUARDED, problems
from app.backend.errors.problems import ApiError, field_problem
from app.backend.filters.observation_filter import ObservationFilterService
from app.backend.filters.observation_frequency_filter import ObservationFrequencyFilter
from app.backend.filters.observation_report_filter import ObservationReportFilter, ReportBand
from app.backend.models.observation import Observation, ObservationFrequency, ObservationTag, SignalType, Tag
from app.backend.models.place import Place
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.services import idempotency
from app.backend.services.audit import create_audit_log
from app.backend.services.events import publish_observation_changed
from app.backend.services.files.serve import file_headers
from app.backend.services.media import uploads
from app.backend.services.observation_report_service import ObservationReportService, ReportCoverage, archived_name
from app.backend.services.places.refs import place_refs
from app.backend.services.report_files import report_directory
from app.backend.services.units import (
    asked_unit_ids,
    coverage_units,
    current_units_of_group,
    observation_unit_labels,
    observation_unit_rows,
    observation_units_any,
    unit_ids_of_kind,
    unit_labels,
)
from app.backend.utils.columns import mapped_attribute, not_archived, select_columns
from app.backend.utils.db_errors import is_write_conflict
from app.backend.utils.logging_config import request_id_context
from app.backend.utils.row_locks import lock_first, start_write

router = APIRouter(prefix=ObservationRoutes.BASE.value, tags=[ObservationRoutes.tag()])

# The chunk a report file is streamed in
REPORT_CHUNK_BYTES = 64 * 1024


OBSERVATION_LOAD_OPTIONS = (
    selectinload(mapped_attribute(Observation.media_files)),
    selectinload(mapped_attribute(Observation.tags)),
    selectinload(mapped_attribute(Observation.user)),
    selectinload(mapped_attribute(Observation.disappeared_by_user)),
    selectinload(mapped_attribute(Observation.all_frequencies)),
)


async def _load_observation(session: AsyncSession, observation_id: int) -> Observation:
    """Re-select with every relationship the response needs (refresh() does not load relationships)"""
    result = await session.exec(
        select(Observation).where(col(Observation.id) == observation_id).options(*OBSERVATION_LOAD_OPTIONS)
    )
    return result.one()


async def _load_observation_response(session: AsyncSession, auth: AuthContext,
                                     observation_id: int) -> ObservationWithMedia:
    """The answer of a write route: media_ids only with media.view in effect at the post (observations_to_response)"""
    return (await observations_to_response(session, auth, [await _load_observation(session, observation_id)]))[0]


async def _validate_and_get_tags(session: AsyncSession, tag_ids: List[int], keep_ids: Optional[List[int]] = None) -> List[Tag]:
    """
    Validate that all tag IDs exist and are not deleted.
    Tags listed in keep_ids (already attached to the observation) may stay even if soft-deleted,
    so editing an observation never silently drops history.
    Returns a list of Tag instances ready to be associated with an observation.
    """
    condition = not_archived(Tag)
    if keep_ids:
        condition = or_(condition, col(Tag.id).in_(list(keep_ids)))
    result = await session.exec(
        select(Tag).where(col(Tag.id).in_(tag_ids), condition)
    )
    tags = list(result.all())

    found_ids = {t.id for t in tags}
    missing_ids = [tid for tid in tag_ids if tid not in found_ids]
    if missing_ids:
        raise ApiError(ErrorCode.TAGS_NOT_FOUND, tag_ids=missing_ids)

    return tags


@router.get(
    ObservationRoutes.LIST_ALL.value,
    responses=problems(
        AccessErrorCode.FILTER_OUTSIDE_SCOPE, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *GUARDED,
    ),
)
async def list_observations(
        filters: Annotated[ObservationFilterParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.OBSERVATION_VIEW]))]
) -> List[ObservationWithMedia]:
    """List observations with the ids of their media. Every filter is an optional query parameter.

    The observations of the posts where observation.view is in effect; archived ones only with include_deleted
    (requires observation.archive), and only at the posts where observation.archive is in effect. post_ids, corps_ids
    and brigade_ids keep the ids within the caller's rights and drop the others; a field with none inside answers
    403 filter_outside_scope (API.md "Filters outside your rights"). Media files are loaded with selectinload: two
    queries for any number of observations."""
    archived = AccessControlService.archived_scope(auth, filters, Permissions.OBSERVATION_ARCHIVE)
    filters = await narrow_data_filters(session, auth, filters, filters.placement, [Permissions.OBSERVATION_VIEW],
                                        archived)
    params = ObservationFilterService.criteria(filters)
    filtered_post_ids = AccessControlService.resolve_scope_many(auth, Permissions.OBSERVATION_VIEW, params.post_ids)
    units = observation_units_any(auth.tree, asked_unit_ids(params), params.placement)

    # Build base query and apply filters
    query = select(Observation).options(*OBSERVATION_LOAD_OPTIONS)
    query = ObservationFilterService.apply_filters(query, params, filtered_post_ids, archived_post_ids=archived,
                                                   unit_condition=units)

    # Execute query
    result = await session.exec(query)
    observations = result.all()

    return await observations_to_response(session, auth, observations)


@router.post(
    ObservationRoutes.CREATE.value,
    responses={
        **with_headers(200, "The observation (the stored one again for a repeated Idempotency-Key)",
                       CREATE_OBSERVATION_HEADERS),
        **problems(
            ErrorCode.SIGNAL_TYPE_INACTIVE, AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.POST_ACCESS_DENIED,
            AccessErrorCode.POST_WRITE_DENIED, ErrorCode.POST_NOT_FOUND, ErrorCode.POST_ARCHIVED,
            ErrorCode.SIGNAL_TYPE_NOT_FOUND, ErrorCode.TAGS_NOT_FOUND, ErrorCode.IDEMPOTENCY_KEY_REUSED, *GUARDED,
        ),
    },
)
async def create_observation(
        request: Request,
        response: Response,
        observation_data: ObservationCreate,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_CREATE])),
        ],
        idempotency_key: Annotated[Optional[str], Header(alias=IDEMPOTENCY_KEY,
                                                         description=IDEMPOTENCY_KEY_DESCRIPTION)] = None,
) -> ObservationWithMedia:
    """
    Create new observation.
    Needs observation.view and observation.create in effect at the post. An archived post: 409 post_archived.
    Note: Field validation is handled by Pydantic model validators.

    With Idempotency-Key (API.md "Creating an observation") a lost answer is safe to retry: the same key and request
    again answers the stored observation as it is now (also when archived since) with Idempotency-Replayed: true,
    after the same access checks; nothing is written again (no audit row, no event). A post archived since replays
    only for a caller whose rights reach it from above (a grant at the archived post itself no longer applies: 403).
    """
    current_user = auth.user
    if idempotency_key is not None and not idempotency.valid_key(idempotency_key):
        raise field_problem(FieldErrorCode.IDEMPOTENCY_KEY_INVALID, ("header", IDEMPOTENCY_KEY))
    # Access first: an unknown post id and a foreign one answer alike (403); only a caller whose permissions apply
    # at every post (held at the root) learns 404. A repeated key is looked at only after these checks
    AccessControlService.check_post(auth, Permissions.OBSERVATION_VIEW, observation_data.post_id, "observation")
    AccessControlService.check_post(auth, Permissions.OBSERVATION_CREATE, observation_data.post_id, "observation")

    # Values of the caller and the request read once: a rollback expires every loaded object
    user_id = current_user.id
    username = current_user.username
    audit_client = client_info(request, auth)
    # The request as the client sent it (a default such as observed_at = now differs on every retry)
    keyed = idempotency.IdempotentRequest.of(
        user_id, create_observation.__name__, idempotency_key,
        observation_data.model_dump(mode="json", exclude_unset=True)) if idempotency_key is not None else None

    async def write() -> Tuple[int, bool]:
        """The whole write, from the post lock to the commit: nothing of it survives a rollback, so it can run again.
        The observation id and whether it is a replay of a stored key (nothing written then)"""
        # A shared lock on the post first (the write begins with it): creates at one post run side by side, an archive of
        # the post or of a unit above it waits for them, and a create after it sees the archived post. Without it the
        # insert met a post row archived after the request's snapshot (MariaDB 1020, a 500). A post the request's tree does
        # not know is not locked (no gap lock on a row that may not exist): it is read and answers 404.
        of_post = select(Post).where(col(Post.id) == observation_data.post_id)
        if observation_data.post_id in auth.tree.post_group:
            post = await lock_first(session, of_post, shared=True)
        else:
            post = (await session.exec(of_post)).first()
        if not post:
            raise ApiError(ErrorCode.POST_NOT_FOUND, post_id=observation_data.post_id)
        # A key stored already, read after the post lock and before every state check: a repeat of a stored create
        # answers it even when the post, the signal type or a tag was archived since
        if keyed is not None:
            try:
                stored = await idempotency.stored_resource(session, keyed)
            except CodedError as exc:
                raise ApiError.from_coded(exc) from exc
            if stored is not None:
                return stored, True
        refuse_archived_post(post)

        # Validate signal_type exists and is active
        signal_type_result = await session.exec(
            select(SignalType).where(
                col(SignalType.id) == observation_data.signal_type_id,
                not_archived(SignalType)
            )
        )
        signal_type = signal_type_result.first()
        if not signal_type:
            raise ApiError(ErrorCode.SIGNAL_TYPE_NOT_FOUND, signal_type_id=observation_data.signal_type_id)
        if not signal_type.is_active:
            raise ApiError(ErrorCode.SIGNAL_TYPE_INACTIVE, signal_type_name=signal_type.name)

        # Validate and get tags if provided
        tags = []
        if observation_data.tag_ids:
            tags = await _validate_and_get_tags(session, observation_data.tag_ids)

        observation = Observation(
            post_id=observation_data.post_id,
            signal_type_id=observation_data.signal_type_id,
            observed_at=observation_data.observed_at,
            duration_seconds=observation_data.duration_seconds,
            comment=observation_data.comment,
            user_id=user_id,
            tags=tags,
            all_frequencies=frequency_rows(observation_data.frequencies),
        )
        if observation_data.confidence_level is not None:    # omitted: the model's default (medium)
            observation.confidence_level = observation_data.confidence_level

        session.add(observation)
        await session.flush()
        if keyed is not None:
            # The key with what it made, in the same commit: a second request with the key that read it before this
            # commit fails here on the unique index and runs its write again (below)
            await idempotency.record(session, keyed, observation.id)
        # The units the post sits in now, recorded once with the observation (services/units.py). Read from the database
        # after the post lock, not from the tree of the request: a unit added or a group moved since the tree was loaded
        # is in the history row. A brigade move does not lock its posts, so a move between the post lock and this read can
        # still be missed (accepted, rare)
        units = await current_units_of_group(session, post.group_id)
        session.add_all(observation_unit_rows(units, observation.id, observation.created_at))
        # The audit row in the same transaction as the observation (one commit): a failure before it stores neither, so
        # the client never gets a 500 for an observation that exists (a retry would create it twice)
        await create_audit_log(
            session, AuditEvent.OBSERVATION_CREATE,
            params={"post_name": post.name, "observation_id": observation.id, "signal_type_code": signal_type.code},
            scope=Node.post(observation_data.post_id),
            resource_id=observation.id,
            user_id=user_id,
            new_values=observation_audit_values(observation),
            **audit_client
        )
        publish_observation_changed(session, observation.id, observation_data.post_id, ObservationChange.CREATED)
        await session.commit()
        return observation.id, False

    # A write conflict (MariaDB 1020 / 1213: a row the insert checks changed after the read view, e.g. the creator's
    # users row edited by an administrator) stored nothing; the write runs once more in a new transaction. A second
    # conflict, or any other error, propagates (global 500). The unique index of the keys refusing this request's key
    # (another request with it committed first; MariaDB answers 1062, measured) stored nothing either: the write runs
    # once more and its read finds the key. That rerun does not spend the conflict retry.
    conflict_retried = False
    key_rerun = False
    while True:
        try:
            observation_id, replayed = await write()
            break
        except IntegrityError as exc:
            if keyed is None or key_rerun or not idempotency.is_key_conflict(exc):
                raise
            await session.rollback()
            key_rerun = True
            logger.info("observation create: the Idempotency-Key was stored by a concurrent request, reading it")
        except OperationalError as exc:
            if conflict_retried or not is_write_conflict(exc):
                raise
            await session.rollback()
            conflict_retried = True
            logger.warning("observation create: write conflict (database error {}), retrying once",
                           exc.orig.args[0] if exc.orig else None)     # a write conflict always has its error number

    if replayed:
        response.headers[IDEMPOTENCY_REPLAYED] = "true"
        logger.info(f"User {username} repeated the create of observation {observation_id} (Idempotency-Key)")
    else:
        logger.info(f"User {username} created observation {observation_id}")
    return await _load_observation_response(session, auth, observation_id)


@router.put(
    ObservationRoutes.OBSERVATION_BY_ID.value,
    responses=problems(
        ErrorCode.SIGNAL_TYPE_INACTIVE, AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER,
        AccessErrorCode.POST_ACCESS_DENIED, AccessErrorCode.POST_WRITE_DENIED, ErrorCode.OBSERVATION_NOT_FOUND,
        ErrorCode.POST_ARCHIVED, ErrorCode.SIGNAL_TYPE_NOT_FOUND, ErrorCode.TAGS_NOT_FOUND, *GUARDED,
    ),
)
async def update_observation(
        request: Request,
        observation_id: int,
        observation_data: ObservationUpdate,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_UPDATE])),
        ]
) -> ObservationWithMedia:
    """
    Update existing observation (tags included).
    Needs observation.view and observation.update in effect at its post; owner or observation.manage_any there.
    Archived observations answer 404 until restored (POST /{observation_id}/restore); an archived post: 409 post_archived.
    """
    current_user = auth.user
    # Get observation by ID with tags and bands pre-loaded, locked: concurrent changes run one after another
    query = select(Observation).where(
        col(Observation.id) == observation_id
    ).options(selectinload(mapped_attribute(Observation.tags)), selectinload(mapped_attribute(Observation.all_frequencies)))
    observation = await lock_first(session, query)

    if not observation:
        raise ApiError(ErrorCode.OBSERVATION_NOT_FOUND)

    # Store old values for auditing
    old_values = observation_audit_values(observation)

    # Permission at the observation's post, then ownership
    AccessControlService.check_post(auth, Permissions.OBSERVATION_VIEW, observation.post_id, "observation")
    AccessControlService.check_post(auth, Permissions.OBSERVATION_UPDATE, observation.post_id, "observation")
    AccessControlService.check_observation_ownership(auth, observation)
    await ensure_post_not_archived(session, observation.post_id)

    if observation.is_deleted:
        raise ApiError(ErrorCode.OBSERVATION_NOT_FOUND)

    if observation_data.signal_type_id is not None and observation_data.signal_type_id != observation.signal_type_id:
        signal_type_result = await session.exec(
            select(SignalType).where(
                col(SignalType.id) == observation_data.signal_type_id,
                not_archived(SignalType)
            )
        )
        signal_type = signal_type_result.first()
        if not signal_type:
            raise ApiError(ErrorCode.SIGNAL_TYPE_NOT_FOUND, signal_type_id=observation_data.signal_type_id)
        if not signal_type.is_active:
            raise ApiError(ErrorCode.SIGNAL_TYPE_INACTIVE, signal_type_name=signal_type.name)

    update_data = observation_data.model_dump(exclude_unset=True, exclude={"tag_ids"})
    if "observed_at" in update_data and observation.disappeared_at is not None:
        # the duration of a disappeared observation follows its start unless the request sets it
        duration = disappeared_duration(update_data["observed_at"], observation.disappeared_at, "observed_at")
        update_data.setdefault("duration_seconds", duration)
    for field, value in update_data.items():
        setattr(observation, field, value)

    observation.updated_at = datetime.now(timezone.utc)

    # Update tags if provided in request (including null/empty list to clear)
    # Using model_dump(exclude_unset=True) to check if key was actually in request
    if "tag_ids" in observation_data.model_dump(exclude_unset=True):
        if observation_data.tag_ids:
            tags = await _validate_and_get_tags(session, observation_data.tag_ids, keep_ids=[t.id for t in observation.tags])
            observation.tags = tags
        else:
            observation.tags = []

    session.add(observation)

    # One transaction: flush and refresh (server-side values for the audit) before the audit row, a single commit.
    # A failure of the audit row stores no update (a second transaction answered 500 for a stored update)
    await session.flush()
    await session.refresh(observation)

    await create_audit_log(
        session, AuditEvent.OBSERVATION_UPDATE,
        params=await _observation_params(session, observation),
        scope=Node.post(observation.post_id),
        resource_id=observation.id,
        user_id=current_user.id,
        old_values=old_values,
        new_values=observation_audit_values(observation),
        **client_info(request, auth)
    )
    publish_observation_changed(session, observation.id, observation.post_id, ObservationChange.UPDATED)
    await session.commit()

    return await _load_observation_response(session, auth, observation.id)


@router.post(
    ObservationRoutes.MARK_DISAPPEARED.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER, AccessErrorCode.POST_ACCESS_DENIED,
        AccessErrorCode.POST_WRITE_DENIED, ErrorCode.OBSERVATION_NOT_FOUND, ErrorCode.POST_ARCHIVED, *GUARDED,
    ),
)
async def mark_observation_disappeared(
        request: Request,
        observation_id: int,
        disappeared_data: ObservationDisappeared,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_UPDATE])),
        ]
) -> MessageResponse:
    """
    Mark observation as disappeared.
    Needs observation.view and observation.update in effect at its post; owner or observation.manage_any there.
    An archived post: 409 post_archived.
    """
    current_user = auth.user
    observation = await lock_first(session, select(Observation).where(
        col(Observation.id) == observation_id,
        not_archived(Observation)
    ))

    if not observation:
        raise ApiError(ErrorCode.OBSERVATION_NOT_FOUND)

    # Store old values for auditing
    old_values = observation.model_dump()

    # Permission at the observation's post, then ownership
    AccessControlService.check_post(auth, Permissions.OBSERVATION_VIEW, observation.post_id, "observation")
    AccessControlService.check_post(auth, Permissions.OBSERVATION_UPDATE, observation.post_id, "observation")
    AccessControlService.check_observation_ownership(auth, observation)
    await ensure_post_not_archived(session, observation.post_id)

    duration = disappeared_duration(observation.observed_at, disappeared_data.disappeared_at, "disappeared_at")

    observation.status = ObservationStatus.DISAPPEARED.value
    observation.disappeared_at = disappeared_data.disappeared_at
    observation.disappeared_by = current_user.id
    observation.updated_at = datetime.now(timezone.utc)
    observation.duration_seconds = duration

    session.add(observation)

    # Create audit log
    await create_audit_log(
        session, AuditEvent.OBSERVATION_DISAPPEAR,
        params=await _observation_params(session, observation),
        scope=Node.post(observation.post_id),
        resource_id=observation.id,
        user_id=current_user.id,
        old_values=old_values,
        new_values=observation.model_dump(),
        **client_info(request, auth)
    )
    publish_observation_changed(session, observation.id, observation.post_id, ObservationChange.UPDATED)
    await session.commit()

    return MessageResponse(message="Observation marked as disappeared")


@router.get(ObservationRoutes.REPORT_TYPES.value, responses=problems(*GUARDED))
async def get_report_types(
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.OBSERVATION_VIEW]))]
) -> List[ReportTypeChoice]:
    """
    Returns available observation report types for web UI select/dropdown.
    Each entry: {value, label (Ukrainian), description (Ukrainian)}
    """
    return ObservationReportType.choices()


# Observation ids per read of the tags on the report's rows (an IN list of at most this many)
_TAG_READ_BATCH = 1000


async def _tags_on_rows(session: AsyncSession, tag_ids: List[int], observation_ids: List[int]) -> Set[int]:
    """The tags of tag_ids attached to an observation of the report (a preset loads no tags): read in batches,
    stopping once every one is found"""
    found: Set[int] = set()
    for start in range(0, len(observation_ids), _TAG_READ_BATCH):
        wanted = [tag_id for tag_id in tag_ids if tag_id not in found]
        if not wanted:
            break
        rows = await session.exec(select(ObservationTag.tag_id).distinct().where(
            col(ObservationTag.tag_id).in_(wanted),
            col(ObservationTag.observation_id).in_(observation_ids[start:start + _TAG_READ_BATCH])))
        found.update(rows.all())
    return found


async def _report_filter_names(session: AsyncSession, auth: AuthContext, params: ObservationReportParams,
                               frequencies: List[ReportBand]) -> Dict[str, Dict[int, str]]:
    """The names the report's filter rows may print, one read per kind, archived posts, signal types and tags
    marked: every post of post_ids (each was checked against the caller's scope); a signal type of signal_type_ids
    where signal_type.view is held anywhere or the type is in the rows; a tag of tag_ids where tag.view is held
    anywhere or the tag is on a row; a user of user_ids / disappeared_by_ids who is the caller, whose home node
    user.view covers (covers_home: a home post, a home group or none), or who is the author or disappeared_by of a row. Any other id stays #id."""
    observations = {band.observation_id: band.observation for band in frequencies}.values()
    names: Dict[str, Dict[int, str]] = {}
    if params.post_ids:
        post_rows = await session.exec(select(Post.id, Post.name, Post.is_deleted).where(col(Post.id).in_(params.post_ids)))
        names["posts"] = {post_id: archived_name(name, archived) for post_id, name, archived in post_rows.all()}
    if params.signal_type_ids:
        in_rows = {observation.signal_type_id for observation in observations}
        named_types = [type_id for type_id in params.signal_type_ids
                       if type_id in in_rows or auth.has_anywhere(Permissions.SIGNAL_TYPE_VIEW)]
        if named_types:
            type_rows = await session.exec(select(SignalType.id, SignalType.name, SignalType.is_deleted)
                                           .where(col(SignalType.id).in_(named_types)))
            names["signal_types"] = {type_id: archived_name(name, archived) for type_id, name, archived in type_rows.all()}
    if params.tag_ids:
        named_tags = list(params.tag_ids)
        if not auth.has_anywhere(Permissions.TAG_VIEW):
            named_tags = sorted(await _tags_on_rows(session, named_tags, [o.id for o in observations]))
        if named_tags:
            tag_rows = await session.exec(select(Tag.id, Tag.name, Tag.is_deleted).where(col(Tag.id).in_(named_tags)))
            names["tags"] = {tag_id: archived_name(name, archived) for tag_id, name, archived in tag_rows.all()}
    if params.place_ids:
        # Places are a dictionary every logged-in user reads: any id may be named
        place_rows = await session.exec(select(Place.id, Place.name, Place.is_deleted)
                                        .where(col(Place.id).in_(params.place_ids)))
        names["places"] = {place_id: archived_name(name, archived) for place_id, name, archived in place_rows.all()}
    asked_users = set(params.user_ids or ()) | set(params.disappeared_by_ids or ())
    if asked_users:
        users_in_rows: Set[Optional[int]] = {observation.user_id for observation in observations}
        users_in_rows |= {observation.disappeared_by for observation in observations}
        user_rows = await session.exec(
            select_columns(User.id, User.username, User.username_alias, User.post_id, User.home_group_id)
            .where(col(User.id).in_(sorted(asked_users))))
        names["users"] = {
            user_id: alias or username for user_id, username, alias, post_id, home_group_id in user_rows.all()
            if user_id == auth.user.id or user_id in users_in_rows
            or auth.covers_home(Permissions.USER_VIEW, post_id, home_group_id)
        }
    return names


@router.post(
    ObservationRoutes.REPORT.value,
    response_class=Response,
    openapi_extra={WORKSPACE_READ: True},     # an export: reads and writes only its audit row
    responses={
        **file_response("Excel report", [ContentType.XLSX],
                            {"Content-Disposition": disposition_header(Disposition.ATTACHMENT.value, "report.xlsx"),
                             **FILE_SAFETY_HEADERS}),
        **problems(
            AccessErrorCode.FILTER_OUTSIDE_SCOPE, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION,
            ErrorCode.REPORT_TOO_LARGE, *GUARDED,
        ),
    },
)
async def generate_observation_report(
        request: Request,
        params: ObservationReportParams,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE]))]
) -> Response:
    """
    Generate an Excel (.xlsx) report for observations (observation.view and export.create).
    Every export writes one audit row (category exports) and the file carries the request id it is written under.

    The report header contains the filter criteria used (in Ukrainian).
    One row per frequency band (rc_freq_part, rc_freq_grouped: rc bands; video_freq_part, video_freq_grouped: video
    bands; all_fields: every band);
    the observation columns repeat for each of its bands. Bands of archived observations and archived bands
    appear only with include_deleted (requires observation.archive), and only for the posts where
    observation.archive is in effect. Only the posts where both observation.view and export.create are in effect
    are included. post_ids, corps_ids and brigade_ids keep the ids within those rights (a unit: inside a subtree
    where scope_group.view is held, or for each of the two permissions on one path with a node where it is held, each
    permission separately) and drop the others; a field with none inside answers 403 filter_outside_scope. The
    filter rows and the audit row name the kept ids only (the filter rows name every kept unit).
    corps_ids / brigade_ids narrow the report to observations of these units (placement: recorded, where the post
    was when the observation was created, or current, where it is now); access follows the current tree, and with
    placement recorded a unit is also within when it is recorded on an observation the report can include.
    The audit row counts the dropped ids in dropped_count (absent when none was dropped).
    all_fields columns: user, post, post code, corps, brigade (as the placement says; an archived unit is marked),
    signal type, category, status, confidence level, band kind, emitter group, frequency min/max/center, bandwidth,
    observed date, observed time, disappeared time, duration (minutes, one decimal), disappearance marked by,
    comment, creation date, tags, archived (the band or its observation). rc_freq_part / video_freq_part columns:
    observed date, start time, disappeared time, signal type, frequency min/max, comment;
    rc_freq_grouped / video_freq_grouped: the same with the emitter group after frequency max; the presets show
    archived rows in grey italics. A disappeared time on a later Kyiv day than the observed one carries the number
    of days after it (+N).
    Rows are ordered by observed time, then observation, then band; the row fill alternates per observation.
    Archived tags, signal types and categories are marked.
    The filter rows name the posts of post_ids, the signal types of signal_type_ids where signal_type.view is held
    or the type is in the rows, the tags of tag_ids where tag.view is held or the tag is on a row, and the users of
    user_ids / disappeared_by_ids only where the caller is the user, user.view covers the user, or the user wrote or
    marked a row; any other id is printed as #id. Archived posts, signal types and tags there are marked.
    An empty list filter answers 422 too_short.
    All datetimes are displayed in Kyiv local time (EET/EEST).
    A report has at most settings.reports.max_rows band rows (20000 by default); a larger result answers 422
    report_too_large with max_rows: narrow the filters.

    Filters: every filter of GET /observations/list-all (the plurals), plus observation_ids, combined with AND.
    Band conditions (the report type's kind, else frequency_kind; the center and bandwidth ranges) hold for the same
    band. band_rows matching (the default): the rows are the bands meeting them; all: every band the observation may
    show (of the report type's kind) when one of them meets them. With include_deleted, archived bands match too
    (at the posts where observation.archive is in effect); the list matches active bands only.
    """
    archived = AccessControlService.archived_scope(auth, params, Permissions.OBSERVATION_ARCHIVE)
    # The owner rule of scope filters: the ids outside the report's rights (both permissions) are dropped here, so the
    # rows, the filter block and the audit row name only the narrowed ids; none inside: 403 filter_outside_scope
    report_rights = (Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE)
    asked = params
    params = await narrow_data_filters(session, auth, params, params.placement, report_rights, archived)
    dropped_count = AccessControlService.dropped_count(asked, params)
    scope = AccessControlService.scope_for_all(auth, Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE)
    asked_units = asked_unit_ids(params)
    limit = settings.reports.max_rows
    # Plain column rows (ReportBand), not entities with relations: a 20000-row report holds a few MB, not hundreds
    frequencies = await ObservationReportFilter.load_rows(
        session, params, scope, archived, limit=limit + 1,
        unit_condition=observation_units_any(auth.tree, asked_units, params.placement),
    )
    if len(frequencies) > limit:
        raise ApiError(ErrorCode.REPORT_TOO_LARGE, max_rows=limit)
    units = {}
    if params.report_type == ObservationReportType.ALL_FIELDS:      # the only report with unit columns
        units = await observation_unit_labels(
            session, auth.tree, {band.observation.id: band.observation for band in frequencies}.values(),
            params.placement)
    # The filter rows name the units the narrowing kept, by the rule that kept them: node_named with each right of the
    # report (scope_group.view over the unit, or on one path with a node where the right is held: the units of the
    # caller's posts the coverage line names) or recorded on an observation the report can include. An id of another
    # kind than its field is shown as its number.
    unit_filters = await unit_labels(session, unit_ids_of_kind(auth.tree, asked_units))

    # The units of the posts the caller reads observations of: named as the unit columns of post responses name them
    if scope is None:
        coverage = ReportCoverage(all_posts=True, post_count=0)
    else:
        covered_posts = scope - auth.tree.archived_posts
        coverage = ReportCoverage(
            all_posts=False, post_count=len(covered_posts),
            units=tuple((await unit_labels(session, coverage_units(auth.tree, covered_posts))).values()))
    names = await _report_filter_names(session, auth, params, frequencies)
    places = {}
    if params.report_type == ObservationReportType.ALL_FIELDS:      # the only report with place columns
        places = await place_refs(session, {band.observation.post.place_id for band in frequencies
                                            if band.observation.post is not None and band.observation.post.place_id})
    export_id = request_id_context.get()
    # The workbook is written to a file of the temp directory and streamed from it, never held whole in memory. The
    # build takes seconds for a large report: a worker thread, so the loop serves other requests meanwhile. It reads
    # only what is loaded (the rows, the names and labels above) and never the session, which this request does not
    # touch until the thread is done. The file is removed on every way out: a failure here, or after the answer.
    temp_dir = await run_in_threadpool(report_directory, settings.storage.temp_path)
    report_path = temp_dir / f"report_{uuid.uuid4().hex}.xlsx"
    handed_over = False
    try:
        file_sha256 = await run_in_threadpool(
            ObservationReportService.generate_excel_file, report_path, frequencies, params,
            units=units, unit_filters=unit_filters, export_id=export_id, coverage=coverage, names=names, places=places)
        response = await _commit_report_audit(
            request, session, auth, params, frequencies, scope=scope, asked_units=asked_units,
            dropped_count=dropped_count, file_sha256=file_sha256, report_path=report_path)
        handed_over = True
        return response
    finally:
        if not handed_over:
            report_path.unlink(missing_ok=True)


def _stream_report_file(path: Path) -> Iterator[bytes]:
    """The chunks of a report file, removed when the stream ends (also when the client leaves it half read)"""
    try:
        with open(path, "rb") as handle:
            while chunk := handle.read(REPORT_CHUNK_BYTES):
                yield chunk
    finally:
        path.unlink(missing_ok=True)


async def _commit_report_audit(
        request: Request, session: AsyncSession, auth: AuthContext, params: ObservationReportParams,
        frequencies: List[ReportBand], *, scope: Optional[AbstractSet[int]], asked_units: Dict[ScopeGroupKind, Optional[List[int]]],
        dropped_count: Optional[int], file_sha256: str, report_path: Path) -> Response:
    # The audit row: the read of the report ended its transaction first (start_write), the file is made already
    post_ids = sorted({band.observation.post_id for band in frequencies})
    # The row's filters name the requested posts and units: its scope holds them as well as the posts of the result,
    # so an audit reader of that node never sees the id of a post or unit outside it. User ids (user_ids,
    # disappeared_by_ids) have no node and do not move the scope; a unit id that is no group is left out as well.
    named_posts = set(post_ids) | set(params.post_ids or ())
    named_units = {unit_id for ids in asked_units.values() for unit_id in ids or ()
                   if unit_id in auth.tree.group_parent}
    if named_posts or named_units:
        audit_scope = auth.tree.lowest_common_node(named_posts, named_units)
    else:
        audit_scope = ROOT if scope is None else auth.tree.lowest_common_node(scope)
    filters = params.model_dump(mode="json", exclude_unset=True)
    if "observation_ids" in filters:
        filters["observation_ids_count"] = len(filters.pop("observation_ids") or [])
    await start_write(session)
    await create_audit_log(
        session, AuditEvent.OBSERVATION_REPORT_EXPORT,
        params={"report_type": params.report_type.value, "row_count": len(frequencies),
                "observation_count": len({band.observation_id for band in frequencies}),
                "result_post_count": len(post_ids), "coverage": "all" if scope is None else "limited",
                "file_sha256": file_sha256, "dropped_count": dropped_count or None},
        scope=audit_scope, user_id=auth.user.id, new_values={"filters": filters, "post_ids": post_ids},
        **client_info(request, auth),
    )
    await session.commit()

    filename = f"observations_report_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.xlsx"
    headers = file_headers(content_type=ContentType.XLSX.value, filename=filename, disposition=Disposition.ATTACHMENT,
                           etag=None)
    headers["Content-Length"] = str((await run_in_threadpool(report_path.stat)).st_size)
    return StreamingResponse(_stream_report_file(report_path), headers=headers,
                             background=BackgroundTask(report_path.unlink, missing_ok=True))


async def _observation_params(session: AsyncSession, observation: Observation) -> dict:
    """Params of an observation event: the post name and signal type code as they are now (one small read of the two
    columns; create has both rows loaded and names them itself)"""
    post_name, signal_type_code = (await session.exec(
        select(
            select(Post.name).where(col(Post.id) == observation.post_id).scalar_subquery(),
            select(SignalType.code).where(col(SignalType.id) == observation.signal_type_id).scalar_subquery(),
        )
    )).one()
    return {"post_name": post_name, "observation_id": observation.id, "signal_type_code": signal_type_code}


async def _set_observation_archived(
        request: Request,
        session: AsyncSession,
        auth: AuthContext,
        observation_id: int,
        archived: bool,
) -> ObservationWithMedia:
    """Shared body of archive / restore: observation.view and observation.archive in effect at the post, ownership
    (observation.manage_any in effect there overrides), flag flip, audit row. In an archived post only grants
    inherited from a group or the root apply (a grant on the post itself stops applying: 403), and only callers with
    post.archive in effect at the post archive and restore; everyone else gets 409 post_archived. An archive cancels
    the pending uploads of the observation in its transaction (upload_helper.cancel_pending_uploads)."""
    current_user = auth.user
    observation = await lock_first(session, select(Observation).where(col(Observation.id) == observation_id))
    if not observation:
        raise ApiError(ErrorCode.OBSERVATION_NOT_FOUND)
    # Its pending upload sessions next, before any plain read (the snapshot): a chunk writer renewing its claim waits
    # for the archive; a create or a complete waits on the observation row
    pending = await uploads.lock_pending(session, observation_id=observation.id) if archived else []

    AccessControlService.check_post(auth, Permissions.OBSERVATION_VIEW, observation.post_id, "observation")
    AccessControlService.check_post(auth, Permissions.OBSERVATION_ARCHIVE, observation.post_id, "observation")
    AccessControlService.check_observation_ownership(auth, observation)
    if not auth.has_at_post(Permissions.POST_ARCHIVE, observation.post_id):
        await ensure_post_not_archived(session, observation.post_id)

    # The state after the scope and ownership checks: an outsider gets the same 403 whatever the row looks like
    if archived and observation.is_deleted:
        raise ApiError(ErrorCode.OBSERVATION_NOT_FOUND)
    if not archived and not observation.is_deleted:
        raise ApiError(ErrorCode.OBSERVATION_NOT_ARCHIVED)

    if not archived:
        signal_type = (await session.exec(
            select(SignalType).where(col(SignalType.id) == observation.signal_type_id)
        )).first()
        if signal_type is not None and signal_type.is_deleted:
            raise ApiError(ErrorCode.OBSERVATION_SIGNAL_TYPE_ARCHIVED)

    action = "archive" if archived else "restore"
    old_values = observation.model_dump()
    observation.is_deleted = archived
    observation.updated_at = datetime.now(timezone.utc)
    session.add(observation)
    # One commit: the flag flip and the audit row stand or fall together (a second transaction answered 500 for a
    # stored archive / restore, and the retry got 404 / 409)
    await session.flush()

    await create_audit_log(
        session, AuditEvent.OBSERVATION_ARCHIVE if archived else AuditEvent.OBSERVATION_RESTORE,
        params=await _observation_params(session, observation),
        scope=Node.post(observation.post_id),
        resource_id=observation.id,
        user_id=current_user.id,
        old_values=old_values,
        new_values=observation.model_dump(),
        **client_info(request, auth)
    )
    cancelled = await cancel_pending_uploads(request, session, auth, pending, ErrorCode.OBSERVATION_NOT_FOUND)
    # After the last write of the archive (the cancelled uploads): one event for the observation, none per upload
    publish_observation_changed(session, observation.id, observation.post_id,
                                ObservationChange.ARCHIVED if archived else ObservationChange.RESTORED)
    await session.commit()
    await remove_cancelled_parts(session, cancelled)
    logger.info(f"User {current_user.username} {action}d observation {observation.id}"
                + (f", {len(cancelled)} pending uploads cancelled" if cancelled else ""))
    return await _load_observation_response(session, auth, observation.id)


@router.post(
    ObservationRoutes.OBSERVATION_ARCHIVE.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER, AccessErrorCode.POST_ACCESS_DENIED,
        AccessErrorCode.POST_WRITE_DENIED, ErrorCode.OBSERVATION_NOT_FOUND, ErrorCode.OBSERVATION_NOT_ARCHIVED,
        ErrorCode.POST_ARCHIVED, *GUARDED,
    ),
)
async def archive_observation(
        request: Request,
        observation_id: int,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_ARCHIVE])),
        ]
) -> ObservationWithMedia:
    """Archive an observation (is_deleted=true). observation.view and observation.archive in effect at its post;
    owner or observation.manage_any in effect there.

    Nothing is removed: media files stay attached, the row is hidden from lists unless include_deleted=true. Every
    pending resumable upload of the observation is cancelled at once (status aborted, error observation_not_found;
    its received bytes are deleted); a restore does not reopen it. Undo with POST /{observation_id}/restore. Already
    archived or unknown: 404. In an archived post it also needs post.archive in effect at the post (otherwise 409
    post_archived); a grant on the archived post itself no longer applies (403).
    """
    return await _set_observation_archived(request, session, auth, observation_id, archived=True)


@router.post(
    ObservationRoutes.OBSERVATION_RESTORE.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER, AccessErrorCode.POST_ACCESS_DENIED,
        AccessErrorCode.POST_WRITE_DENIED, ErrorCode.OBSERVATION_NOT_FOUND, ErrorCode.OBSERVATION_NOT_ARCHIVED, ErrorCode.OBSERVATION_SIGNAL_TYPE_ARCHIVED,
        ErrorCode.POST_ARCHIVED, *GUARDED,
    ),
)
async def restore_observation(
        request: Request,
        observation_id: int,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_ARCHIVE])),
        ]
) -> ObservationWithMedia:
    """Restore an archived observation (is_deleted=false). Same rules as archive (an archived post: post.archive
    in effect at it). Not archived: 409."""
    return await _set_observation_archived(request, session, auth, observation_id, archived=False)


# =============================================================================
# FREQUENCY BANDS
# =============================================================================
async def _audit_frequency(
        request: Request,
        session: AsyncSession,
        auth: AuthContext,
        event: AuditEvent,
        observation: Observation,
        frequency: ObservationFrequency,
        old_values: Optional[dict] = None,
) -> None:
    """The audit row of a band change and its observation.changed, after the change's last flush"""
    await create_audit_log(
        session, event,
        params={"observation_id": observation.id, "frequency_kind": frequency.kind},
        scope=Node.post(observation.post_id),
        resource_id=frequency.id,
        user_id=auth.user.id,
        old_values=old_values,
        new_values=frequency_audit_values(frequency),
        **client_info(request, auth)
    )
    # A band is part of the observation (read with its bands by GET /observations/list-all): its change is an update of the observation
    publish_observation_changed(session, observation.id, observation.post_id, ObservationChange.UPDATED)


@router.get(
    ObservationRoutes.OBSERVATION_FREQUENCIES.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION,
        AccessErrorCode.POST_ACCESS_DENIED, ErrorCode.OBSERVATION_NOT_FOUND, *GUARDED,
    ),
)
async def list_observation_frequencies(
        observation_id: int,
        params: Annotated[ObservationFrequencyListParams, Depends()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.OBSERVATION_VIEW]))]
) -> List[ObservationFrequencyResponse]:
    """Bands of one observation. Archived bands and bands of an archived observation need include_deleted=true
    (requires observation.archive) and observation.archive in effect at the observation's post."""
    archived = AccessControlService.archived_scope(auth, params, Permissions.OBSERVATION_ARCHIVE)
    observation = (await session.exec(select(Observation).where(col(Observation.id) == observation_id))).first()
    if not observation:
        raise ApiError(ErrorCode.OBSERVATION_NOT_FOUND)
    AccessControlService.check_post(auth, Permissions.OBSERVATION_VIEW, observation.post_id, "observation")
    include_deleted = params.include_deleted and (archived is None or observation.post_id in archived)
    if observation.is_deleted and not include_deleted:
        raise ApiError(ErrorCode.OBSERVATION_NOT_FOUND)

    result = await session.exec(ObservationFrequencyFilter.of_observation(observation_id, include_deleted))
    return [ObservationFrequencyResponse.model_validate(f) for f in result.all()]


@router.post(
    ObservationRoutes.OBSERVATION_FREQUENCIES.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER, AccessErrorCode.POST_ACCESS_DENIED,
        AccessErrorCode.POST_WRITE_DENIED, ErrorCode.OBSERVATION_NOT_FOUND, ErrorCode.POST_ARCHIVED, *GUARDED,
    ),
)
async def add_observation_frequency(
        request: Request,
        observation_id: int,
        frequency_data: ObservationFrequencyCreate,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_UPDATE])),
        ]
) -> ObservationFrequencyResponse:
    """Add a band to an observation. observation.view and observation.update in effect at its post; owner or
    observation.manage_any in effect there.
    Archived or unknown observation: 404. An archived post: 409 post_archived (every band change)."""
    observation = await get_observation_for_write(session, auth, observation_id, lock=True)

    frequency = frequency_rows([frequency_data])[0]
    observation.all_frequencies.append(frequency)
    observation.updated_at = datetime.now(timezone.utc)
    session.add(observation)
    # One commit: flush gives the band its id (and the generated bandwidth) for the audit row, so a failure stores no
    # band (a second transaction answered 500 for a stored band and a retry added another)
    await session.flush()
    await _audit_frequency(request, session, auth, AuditEvent.OBSERVATION_FREQUENCY_CREATE, observation, frequency)
    await session.commit()
    return ObservationFrequencyResponse.model_validate(frequency)


@router.put(
    ObservationRoutes.OBSERVATION_FREQUENCY_BY_ID.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER, AccessErrorCode.POST_ACCESS_DENIED,
        AccessErrorCode.POST_WRITE_DENIED, ErrorCode.FREQUENCY_NOT_FOUND, ErrorCode.OBSERVATION_NOT_FOUND,
        ErrorCode.POST_ARCHIVED, *GUARDED,
    ),
)
async def update_observation_frequency(
        request: Request,
        observation_id: int,
        frequency_id: int,
        frequency_data: ObservationFrequencyUpdate,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_UPDATE])),
        ]
) -> ObservationFrequencyResponse:
    """Change fields of one band. Same access rules as adding one. Archived band or observation: 404.
    When frequency_min or frequency_max changes and frequency_center is not sent, the center is recalculated."""
    observation = await get_observation_for_write(session, auth, observation_id, lock=True)
    frequency = get_frequency_or_404(observation, frequency_id)
    if frequency.is_deleted:
        raise ApiError(ErrorCode.FREQUENCY_NOT_FOUND)

    changes = frequency_data.model_dump(exclude_unset=True)
    frequency_min = changes.get("frequency_min", frequency.frequency_min)
    frequency_max = changes.get("frequency_max", frequency.frequency_max)
    if frequency_min >= frequency_max:
        raise field_problem(FieldErrorCode.FREQUENCY_RANGE_INVALID, ("body", "frequency_max"))
    if "kind" in changes:
        changes["kind"] = changes["kind"].value
    if ("frequency_min" in changes or "frequency_max" in changes) and "frequency_center" not in changes:
        changes["frequency_center"] = default_frequency_center(frequency_min, frequency_max)
    frequency_center = changes.get("frequency_center", frequency.frequency_center)
    if {"frequency_min", "frequency_max", "frequency_center"} & changes.keys() and not frequency_min <= frequency_center <= frequency_max:
        raise field_problem(FieldErrorCode.FREQUENCY_CENTER_OUT_OF_RANGE, ("body", "frequency_center"))

    old_values = frequency_audit_values(frequency)
    now = datetime.now(timezone.utc)
    for field, value in changes.items():
        setattr(frequency, field, value)
    frequency.updated_at = now
    observation.updated_at = now
    session.add(observation)
    await session.flush()
    await _audit_frequency(request, session, auth, AuditEvent.OBSERVATION_FREQUENCY_UPDATE, observation, frequency, old_values=old_values)
    await session.commit()
    return ObservationFrequencyResponse.model_validate(frequency)


async def _set_frequency_archived(
        request: Request,
        session: AsyncSession,
        auth: AuthContext,
        observation_id: int,
        frequency_id: int,
        archived: bool,
) -> ObservationFrequencyResponse:
    """Shared body of band archive / restore: observation.view and observation.archive in effect at the post"""
    observation = await get_observation_for_write(
        session, auth, observation_id, lock=True, permission=Permissions.OBSERVATION_ARCHIVE,
    )
    frequency = get_frequency_or_404(observation, frequency_id)
    if archived and frequency.is_deleted:
        raise ApiError(ErrorCode.FREQUENCY_NOT_FOUND)
    if not archived and not frequency.is_deleted:
        raise ApiError(ErrorCode.FREQUENCY_NOT_ARCHIVED)
    if archived:
        await ensure_other_active_frequency(session, observation.id, frequency.id)

    action = "archive" if archived else "restore"
    old_values = frequency_audit_values(frequency)
    now = datetime.now(timezone.utc)
    frequency.is_deleted = archived
    frequency.updated_at = now
    observation.updated_at = now
    session.add(observation)
    await session.flush()
    await _audit_frequency(
        request, session, auth,
        AuditEvent.OBSERVATION_FREQUENCY_ARCHIVE if archived else AuditEvent.OBSERVATION_FREQUENCY_RESTORE,
        observation, frequency, old_values=old_values)
    await session.commit()
    logger.info(f"User {auth.user.username} {action}d frequency {frequency.id} of observation {observation.id}")
    return ObservationFrequencyResponse.model_validate(frequency)


@router.post(
    ObservationRoutes.OBSERVATION_FREQUENCY_ARCHIVE.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER, AccessErrorCode.POST_ACCESS_DENIED,
        AccessErrorCode.POST_WRITE_DENIED, ErrorCode.FREQUENCY_NOT_FOUND, ErrorCode.OBSERVATION_NOT_FOUND,
        ErrorCode.FREQUENCY_NOT_ARCHIVED, ErrorCode.LAST_FREQUENCY_NOT_ARCHIVABLE, ErrorCode.POST_ARCHIVED, *GUARDED,
    ),
)
async def archive_observation_frequency(
        request: Request,
        observation_id: int,
        frequency_id: int,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_ARCHIVE])),
        ]
) -> ObservationFrequencyResponse:
    """Archive a band (is_deleted=true): it leaves the observation response, lists, filters and reports.
    Owner or observation.manage_any, observation.view and observation.archive in effect at the post. Already
    archived, unknown, or archived observation: 404. The last active band of an observation: 409."""
    return await _set_frequency_archived(request, session, auth, observation_id, frequency_id, archived=True)


@router.post(
    ObservationRoutes.OBSERVATION_FREQUENCY_RESTORE.value,
    responses=problems(
        AccessErrorCode.NO_POST_ASSIGNED, AccessErrorCode.OBSERVATION_NOT_OWNER, AccessErrorCode.POST_ACCESS_DENIED,
        AccessErrorCode.POST_WRITE_DENIED, ErrorCode.FREQUENCY_NOT_FOUND, ErrorCode.OBSERVATION_NOT_FOUND,
        ErrorCode.FREQUENCY_NOT_ARCHIVED, ErrorCode.LAST_FREQUENCY_NOT_ARCHIVABLE, ErrorCode.POST_ARCHIVED, *GUARDED,
    ),
)
async def restore_observation_frequency(
        request: Request,
        observation_id: int,
        frequency_id: int,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_ARCHIVE])),
        ]
) -> ObservationFrequencyResponse:
    """Restore an archived band. Same rules as archive. Not archived: 409."""
    return await _set_frequency_archived(request, session, auth, observation_id, frequency_id, archived=False)
