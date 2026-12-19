from contextlib import nullcontext
from typing import Annotated, List

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func
from sqlmodel import col, select

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.helpers.audit_helper import client_info
from app.backend.api.shared.helpers.db_errors import unique_violation_as
from app.backend.api.v1.models.query.tags import TagFilterParams
from app.backend.api.v1.models.request.tags import TagCreate, TagUpdate
from app.backend.api.v1.models.response.tags import TagResponse
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.require import require
from app.backend.enums.audit import AuditEvent
from app.backend.enums.errors import AccessErrorCode, ErrorCode
from app.backend.enums.events import Dictionary
from app.backend.enums.general import Permissions
from app.backend.enums.routes import TagRoutes
from app.backend.errors.openapi import GUARDED, problems
from app.backend.errors.problems import ApiError
from app.backend.filters.tag_filter import TagFilterService
from app.backend.models.observation import Tag
from app.backend.services.audit import create_audit_log
from app.backend.services.events import publish_dictionary_changed
from app.backend.utils.columns import not_archived
from app.backend.utils.row_locks import lock_first

router = APIRouter(prefix=TagRoutes.BASE.value, tags=[TagRoutes.tag()])


@router.get(
    TagRoutes.LIST_ALL.value,
    responses=problems(AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *GUARDED),
)
async def list_tags(
        filters: Annotated[TagFilterParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.TAG_VIEW]))]
) -> List[TagResponse]:
    """Tags with filters, live ones only unless include_deleted (requires tag.archive)."""
    AccessControlService.check_include_deleted(auth, filters, Permissions.TAG_ARCHIVE)
    query = select(Tag)
    query = TagFilterService.apply_filters(query, filters)
    result = await session.exec(query)
    tags = result.all()

    return [TagResponse.model_validate(t) for t in tags]


@router.post(
    TagRoutes.CREATE.value,
    responses=problems(ErrorCode.TAG_NAME_ARCHIVED, ErrorCode.TAG_NAME_TAKEN, *GUARDED),
)
async def create_tag(
        request: Request,
        tag_data: TagCreate,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.TAG_VIEW, Permissions.TAG_CREATE]))]
) -> TagResponse:
    """Add a tag. A name equal to another one, case ignored: tag_name_taken, or tag_name_archived when that one
    is archived (restore it instead)."""
    current_user = auth.user
    existing_result = await session.exec(
        select(Tag).where(
            func.lower(Tag.name) == func.lower(tag_data.name)
        )
    )
    existing_tag = existing_result.first()

    if existing_tag:
        code = ErrorCode.TAG_NAME_ARCHIVED if existing_tag.is_deleted else ErrorCode.TAG_NAME_TAKEN
        raise ApiError(code, name=tag_data.name)

    tag = Tag(name=tag_data.name)

    session.add(tag)

    # Two creates pass the SELECT check together; the unique index decides, the loser is a plain name clash
    # One transaction: the row, its audit row, one commit
    async with unique_violation_as(session, ErrorCode.TAG_NAME_TAKEN, name=tag_data.name):
        await session.flush()
        await session.refresh(tag)
        await create_audit_log(
            session, AuditEvent.TAG_CREATE,
            params={"tag_name": tag.name},
            resource_id=tag.id,
            user_id=current_user.id,
            old_values=None,
            new_values=tag.model_dump(),
            **client_info(request, auth)
        )
        publish_dictionary_changed(session, Dictionary.TAGS)
        await session.commit()

    return TagResponse.model_validate(tag)


@router.get(
    TagRoutes.TAG_BY_ID.value,
    responses=problems(ErrorCode.TAG_NOT_FOUND, *GUARDED),
)
async def get_tag(
        tag_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.TAG_VIEW]))]
) -> TagResponse:
    """One live tag; an archived or unknown one: 404."""
    result = await session.exec(
        select(Tag).where(
            col(Tag.id) == tag_id,
            not_archived(Tag)
        )
    )
    tag = result.first()

    if not tag:
        raise ApiError(ErrorCode.TAG_NOT_FOUND)

    return TagResponse.model_validate(tag)


@router.put(
    TagRoutes.TAG_BY_ID.value,
    responses=problems(
        ErrorCode.TAG_NAME_ARCHIVED, ErrorCode.TAG_NAME_TAKEN, ErrorCode.TAG_NOT_FOUND,
        *GUARDED,
    ),
)
async def update_tag(
        request: Request,
        tag_id: int,
        tag_data: TagUpdate,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.TAG_VIEW, Permissions.TAG_UPDATE]))]
) -> TagResponse:
    """Partial update. A new name follows the rule of create. Archived or unknown: 404 until restored (POST
    /{tag_id}/restore)."""
    current_user = auth.user
    tag = await lock_first(session, select(Tag).where(
        col(Tag.id) == tag_id,
        not_archived(Tag)
    ))

    if not tag:
        raise ApiError(ErrorCode.TAG_NOT_FOUND)

    # Store old values for auditing
    old_values = tag.model_dump()

    if tag_data.name is not None:
        existing_result = await session.exec(
            select(Tag).where(
                func.lower(Tag.name) == func.lower(tag_data.name),
                col(Tag.id) != tag_id
            )
        )
        existing_tag = existing_result.first()

        if existing_tag:
            code = ErrorCode.TAG_NAME_ARCHIVED if existing_tag.is_deleted else ErrorCode.TAG_NAME_TAKEN
            raise ApiError(code, name=tag_data.name)

    update_data = tag_data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(tag, field, value)

    session.add(tag)

    # One transaction: the change, its audit row, one commit; only a new name can hit the unique index
    guard = (unique_violation_as(session, ErrorCode.TAG_NAME_TAKEN, name=tag_data.name)
             if "name" in update_data else nullcontext())
    async with guard:
        await session.flush()
        await session.refresh(tag)
        await create_audit_log(
            session, AuditEvent.TAG_UPDATE,
            params={"tag_name": tag.name},
            resource_id=tag.id,
            user_id=current_user.id,
            old_values=old_values,
            new_values=tag.model_dump(),
            **client_info(request, auth)
        )
        publish_dictionary_changed(session, Dictionary.TAGS)
        await session.commit()

    return TagResponse.model_validate(tag)


@router.post(
    TagRoutes.TAG_ARCHIVE.value,
    responses=problems(ErrorCode.TAG_NOT_FOUND, *GUARDED),
)
async def archive_tag(
        request: Request,
        tag_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.TAG_VIEW, Permissions.TAG_ARCHIVE]))]
) -> TagResponse:
    """Archive a tag (is_deleted=true). Nothing is removed: the row is hidden from lists unless
    include_deleted=true and cannot be used for new data. Undo with POST /{tag_id}/restore. Already archived or unknown: 404."""
    current_user = auth.user
    row = await lock_first(session, select(Tag).where(col(Tag.id) == tag_id, not_archived(Tag)))
    if not row:
        raise ApiError(ErrorCode.TAG_NOT_FOUND)

    old_values = row.model_dump()
    row.is_deleted = True
    session.add(row)
    await create_audit_log(
        session, AuditEvent.TAG_ARCHIVE,
        params={"tag_name": row.name},
        resource_id=row.id,
        user_id=current_user.id,
        old_values=old_values,
        new_values=row.model_dump(),
        **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.TAGS)
    await session.commit()
    await session.refresh(row)
    return TagResponse.model_validate(row)


@router.post(
    TagRoutes.TAG_RESTORE.value,
    responses=problems(ErrorCode.TAG_NOT_FOUND, ErrorCode.TAG_NOT_ARCHIVED, *GUARDED),
)
async def restore_tag(
        request: Request,
        tag_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.TAG_VIEW, Permissions.TAG_ARCHIVE]))]
) -> TagResponse:
    """Restore an archived tag (is_deleted=false). Not archived: 409."""
    current_user = auth.user
    row = await lock_first(session, select(Tag).where(col(Tag.id) == tag_id))
    if not row:
        raise ApiError(ErrorCode.TAG_NOT_FOUND)
    if not row.is_deleted:
        raise ApiError(ErrorCode.TAG_NOT_ARCHIVED)

    old_values = row.model_dump()
    row.is_deleted = False
    session.add(row)
    await create_audit_log(
        session, AuditEvent.TAG_RESTORE,
        params={"tag_name": row.name},
        resource_id=row.id,
        user_id=current_user.id,
        old_values=old_values,
        new_values=row.model_dump(),
        **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.TAGS)
    await session.commit()
    await session.refresh(row)
    return TagResponse.model_validate(row)
