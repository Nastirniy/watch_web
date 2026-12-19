from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Annotated, List

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func
from sqlalchemy.orm import selectinload
from sqlmodel import col, select

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.helpers.audit_helper import client_info
from app.backend.api.shared.helpers.db_errors import unique_violation_as
from app.backend.api.v1.models.query.signal_types import SignalTypeFilterParams
from app.backend.api.v1.models.request.signal_types import SignalTypeCreate, SignalTypeUpdate
from app.backend.api.v1.models.response.signal_types import SignalTypeResponse, SignalTypeWithCategoryResponse
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.auth.require import require
from app.backend.enums.audit import AuditEvent
from app.backend.enums.errors import AccessErrorCode, ErrorCode
from app.backend.enums.events import Dictionary
from app.backend.enums.general import Permissions
from app.backend.enums.routes import SignalTypeRoutes
from app.backend.errors.openapi import GUARDED, problems
from app.backend.errors.problems import ApiError
from app.backend.filters.signal_type_filter import SignalTypeFilterService
from app.backend.models.observation import Category, Observation, SignalType
from app.backend.services.audit import create_audit_log
from app.backend.services.events import publish_dictionary_changed
from app.backend.utils.columns import mapped_attribute, not_archived
from app.backend.utils.row_locks import lock_first

router = APIRouter(prefix=SignalTypeRoutes.BASE.value, tags=[SignalTypeRoutes.tag()])


@router.get(
    SignalTypeRoutes.LIST_ALL.value,
    responses=problems(AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION, *GUARDED),
)
async def list_signal_types(
        filters: Annotated[SignalTypeFilterParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.SIGNAL_TYPE_VIEW]))]
) -> List[SignalTypeResponse]:
    """Signal types with filters, live ones only unless include_deleted (requires signal_type.archive)."""
    AccessControlService.check_include_deleted(auth, filters, Permissions.SIGNAL_TYPE_ARCHIVE)
    query = select(SignalType)
    query = SignalTypeFilterService.apply_filters(query, filters)
    result = await session.exec(query)
    signal_types = result.all()

    return [SignalTypeResponse.model_validate(st) for st in signal_types]


@router.post(
    SignalTypeRoutes.CREATE.value,
    response_model=SignalTypeResponse,
    responses=problems(
        ErrorCode.SIGNAL_TYPE_CODE_ARCHIVED, ErrorCode.SIGNAL_TYPE_CODE_TAKEN, ErrorCode.CATEGORY_NOT_FOUND, *GUARDED,
    ),
)
async def create_signal_type(
        request: Request,
        signal_type_data: SignalTypeCreate,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.SIGNAL_TYPE_VIEW, Permissions.SIGNAL_TYPE_CREATE])),
        ]
) -> SignalType:
    """Add a signal type. category_id, when given, names a live category (404 category_not_found otherwise). A code
    equal to another one, case ignored: signal_type_code_taken, or signal_type_code_archived when that one is
    archived (restore it instead)."""
    current_user = auth.user
    # Validate category if provided
    if signal_type_data.category_id is not None:
        category_result = await session.exec(
            select(Category).where(
                col(Category.id) == signal_type_data.category_id,
                not_archived(Category)
            )
        )
        category = category_result.first()

        if not category:
            raise ApiError(ErrorCode.CATEGORY_NOT_FOUND, category_id=signal_type_data.category_id)

    existing_result = await session.exec(
        select(SignalType).where(
            func.lower(SignalType.code) == func.lower(signal_type_data.code)
        )
    )
    existing_signal_type = existing_result.first()

    if existing_signal_type:
        code = ErrorCode.SIGNAL_TYPE_CODE_ARCHIVED if existing_signal_type.is_deleted else ErrorCode.SIGNAL_TYPE_CODE_TAKEN
        raise ApiError(code, signal_type_code=signal_type_data.code)

    signal_type = SignalType(
        code=signal_type_data.code,
        name=signal_type_data.name,
        category_id=signal_type_data.category_id,
        description=signal_type_data.description,
        is_active=signal_type_data.is_active,
        sort_order=signal_type_data.sort_order,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc)
    )

    session.add(signal_type)

    # Two creates pass the SELECT check together; the unique index decides, the loser is a plain code clash
    # One transaction: the row, its audit row, one commit
    async with unique_violation_as(session, ErrorCode.SIGNAL_TYPE_CODE_TAKEN, signal_type_code=signal_type_data.code):
        await session.flush()
        await session.refresh(signal_type)
        await create_audit_log(
            session, AuditEvent.SIGNAL_TYPE_CREATE,
            params={"signal_type_code": signal_type.code},
            resource_id=signal_type.id,
            user_id=current_user.id,
            old_values=None,
            new_values=signal_type.model_dump(),
            **client_info(request, auth)
        )
        publish_dictionary_changed(session, Dictionary.SIGNAL_TYPES)
        await session.commit()

    return signal_type


@router.get(
    SignalTypeRoutes.SIGNAL_TYPE_BY_ID.value,
    responses=problems(ErrorCode.SIGNAL_TYPE_NOT_FOUND, *GUARDED),
)
async def get_signal_type(
        signal_type_id: int,
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.SIGNAL_TYPE_VIEW]))]
) -> SignalTypeWithCategoryResponse:
    """One live signal type; an archived or unknown one: 404."""
    result = await session.exec(
        select(SignalType).where(
            col(SignalType.id) == signal_type_id,
            not_archived(SignalType)
        ).options(selectinload(mapped_attribute(SignalType.category)))
    )
    signal_type = result.first()

    if not signal_type:
        raise ApiError(ErrorCode.SIGNAL_TYPE_NOT_FOUND)

    return SignalTypeWithCategoryResponse.model_validate(signal_type)


@router.put(
    SignalTypeRoutes.SIGNAL_TYPE_BY_ID.value,
    response_model=SignalTypeResponse,
    responses=problems(
        ErrorCode.SIGNAL_TYPE_CODE_ARCHIVED, ErrorCode.SIGNAL_TYPE_CODE_TAKEN, ErrorCode.CATEGORY_NOT_FOUND,
        ErrorCode.SIGNAL_TYPE_NOT_FOUND, *GUARDED,
    ),
)
async def update_signal_type(
        request: Request,
        signal_type_id: int,
        signal_type_data: SignalTypeUpdate,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.SIGNAL_TYPE_VIEW, Permissions.SIGNAL_TYPE_UPDATE])),
        ]
) -> SignalType:
    """Partial update; a new code or category follows the rules of create. Archived or unknown: 404 until restored
    (POST /{signal_type_id}/restore)."""
    current_user = auth.user
    signal_type = await lock_first(session, select(SignalType).where(
        col(SignalType.id) == signal_type_id,
        not_archived(SignalType)
    ))

    if not signal_type:
        raise ApiError(ErrorCode.SIGNAL_TYPE_NOT_FOUND)

    # Store old values for auditing
    old_values = signal_type.model_dump()

    if signal_type_data.code is not None:
        existing_result = await session.exec(
            select(SignalType).where(
                func.lower(SignalType.code) == func.lower(signal_type_data.code),
                col(SignalType.id) != signal_type_id
            )
        )
        existing_signal_type = existing_result.first()

        if existing_signal_type:
            code = ErrorCode.SIGNAL_TYPE_CODE_ARCHIVED if existing_signal_type.is_deleted else ErrorCode.SIGNAL_TYPE_CODE_TAKEN
            raise ApiError(code, signal_type_code=signal_type_data.code)

    if signal_type_data.category_id is not None:
        category_result = await session.exec(
            select(Category).where(
                col(Category.id) == signal_type_data.category_id,
                not_archived(Category)
            )
        )
        category = category_result.first()

        if not category:
            raise ApiError(ErrorCode.CATEGORY_NOT_FOUND, category_id=signal_type_data.category_id)

    update_data = signal_type_data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(signal_type, field, value)

    signal_type.updated_at = datetime.now(timezone.utc)

    session.add(signal_type)

    # One transaction: the change, its audit row, one commit; only a new code can hit the unique index
    guard = (unique_violation_as(session, ErrorCode.SIGNAL_TYPE_CODE_TAKEN, signal_type_code=signal_type_data.code)
             if "code" in update_data else nullcontext())
    async with guard:
        await session.flush()
        await session.refresh(signal_type)
        await create_audit_log(
            session, AuditEvent.SIGNAL_TYPE_UPDATE,
            params={"signal_type_code": signal_type.code},
            resource_id=signal_type.id,
            user_id=current_user.id,
            old_values=old_values,
            new_values=signal_type.model_dump(),
            **client_info(request, auth)
        )
        publish_dictionary_changed(session, Dictionary.SIGNAL_TYPES)
        await session.commit()

    return signal_type


@router.post(
    SignalTypeRoutes.SIGNAL_TYPE_ARCHIVE.value,
    responses=problems(ErrorCode.SIGNAL_TYPE_HAS_OBSERVATIONS, ErrorCode.SIGNAL_TYPE_NOT_FOUND, *GUARDED),
)
async def archive_signal_type(
        request: Request,
        signal_type_id: int,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.SIGNAL_TYPE_VIEW, Permissions.SIGNAL_TYPE_ARCHIVE])),
        ]
) -> SignalTypeResponse:
    """Archive a signal type (is_deleted=true). Nothing is removed: the row is hidden from lists unless
    include_deleted=true and cannot be used for new data. Undo with POST /{signal_type_id}/restore. Already archived or unknown: 404."""
    current_user = auth.user
    row = await lock_first(session, select(SignalType).where(col(SignalType.id) == signal_type_id, not_archived(SignalType)))
    if not row:
        raise ApiError(ErrorCode.SIGNAL_TYPE_NOT_FOUND)

    observation_result = await session.exec(
        select(Observation).where(col(Observation.signal_type_id) == signal_type_id, not_archived(Observation)).limit(1)
    )
    if observation_result.first() is not None:
        raise ApiError(ErrorCode.SIGNAL_TYPE_HAS_OBSERVATIONS)

    old_values = row.model_dump()
    row.is_deleted = True
    session.add(row)
    await create_audit_log(
        session, AuditEvent.SIGNAL_TYPE_ARCHIVE,
        params={"signal_type_code": row.code},
        resource_id=row.id,
        user_id=current_user.id,
        old_values=old_values,
        new_values=row.model_dump(),
        **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.SIGNAL_TYPES)
    await session.commit()
    await session.refresh(row)
    return SignalTypeResponse.model_validate(row)


@router.post(
    SignalTypeRoutes.SIGNAL_TYPE_RESTORE.value,
    responses=problems(
        ErrorCode.SIGNAL_TYPE_CATEGORY_ARCHIVED, ErrorCode.SIGNAL_TYPE_NOT_FOUND, ErrorCode.SIGNAL_TYPE_NOT_ARCHIVED,
        *GUARDED,
    ),
)
async def restore_signal_type(
        request: Request,
        signal_type_id: int,
        session: SessionDep,
        auth: Annotated[
            AuthContext,
            Depends(require(all=[Permissions.SIGNAL_TYPE_VIEW, Permissions.SIGNAL_TYPE_ARCHIVE])),
        ]
) -> SignalTypeResponse:
    """Restore an archived signal type (is_deleted=false). Not archived: 409."""
    current_user = auth.user
    row = await lock_first(session, select(SignalType).where(col(SignalType.id) == signal_type_id))
    if not row:
        raise ApiError(ErrorCode.SIGNAL_TYPE_NOT_FOUND)
    if not row.is_deleted:
        raise ApiError(ErrorCode.SIGNAL_TYPE_NOT_ARCHIVED)
    if row.category_id is not None:
        category_result = await session.exec(select(Category).where(col(Category.id) == row.category_id))
        category = category_result.first()
        if category is not None and category.is_deleted:
            raise ApiError(ErrorCode.SIGNAL_TYPE_CATEGORY_ARCHIVED)

    old_values = row.model_dump()
    row.is_deleted = False
    session.add(row)
    await create_audit_log(
        session, AuditEvent.SIGNAL_TYPE_RESTORE,
        params={"signal_type_code": row.code},
        resource_id=row.id,
        user_id=current_user.id,
        old_values=old_values,
        new_values=row.model_dump(),
        **client_info(request, auth),
    )
    publish_dictionary_changed(session, Dictionary.SIGNAL_TYPES)
    await session.commit()
    await session.refresh(row)
    return SignalTypeResponse.model_validate(row)
