"""The owner rule of scope filters (2026-11-28) for the lists of observation data: observations, the report, media.

AccessControlService.narrow_scope_filters decides from the request's AuthContext alone. One part needs the database:
with placement recorded, a unit filter names the units an observation recorded at its create, and a post may have
left a unit since. The current tree then refuses a unit the caller's own observations still record (a brigade the
caller's post moved out of). Such a unit stays within when it is recorded on an observation the list could show:
of a post where every one of the list's permissions is in effect, live or archived where the list shows archived
rows; for a media list only an observation with a media row that list shows (a media.view caller learns a past unit
only from media it could list). One query, only for the ids the current tree refuses, only under placement recorded.
"""
from typing import FrozenSet, Optional, Sequence, TypeVar

from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext
from app.backend.enums.general import Permissions, UnitPlacement
from app.backend.services import units as units_service

M = TypeVar("M", bound=BaseModel)      # a query model or a report body


async def narrow_data_filters(session: AsyncSession, auth: AuthContext, params: M, placement: UnitPlacement,
                              rights: Sequence[Permissions],
                              archived_post_ids: Optional[FrozenSet[int]],
                              media: Optional[units_service.MediaShown] = None) -> M:
    """narrow_scope_filters with posts = records = rights (the permissions of the list's rows), plus, under placement
    recorded, the refused units the caller's history records (units_service.recorded_units_within over the posts
    where every one of rights is in effect and archived_post_ids, the list's archived scope of observations: an
    empty set when archived rows are not shown; media: the media rows a media list shows, None for other lists;
    placement: the placement field of params)"""
    recorded: FrozenSet[int] = frozenset()
    if UnitPlacement(placement) is UnitPlacement.RECORDED:
        refused = AccessControlService.refused_unit_ids(auth, params, *rights)
        if refused:
            recorded = await units_service.recorded_units_within(
                session, refused, AccessControlService.scope_for_all(auth, *rights), archived_post_ids, media)
    return AccessControlService.narrow_scope_filters(auth, params, posts=rights, records=rights,
                                                     recorded_units=recorded)
