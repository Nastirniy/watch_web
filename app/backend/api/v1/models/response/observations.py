from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

from pydantic import ConfigDict, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.api.shared.openapi_docs import header
from app.backend.api.v1.models.response.posts import UnitRefResponse
from app.backend.api.v1.models.response.tags import TagBriefResponse
from app.backend.api.v1.models.response.users import UserPublicResponse
from app.backend.enums.general import Permissions, ScopeGroupKind
from app.backend.models.observation import Observation
from app.backend.services.scope.units import recorded_units
from app.backend.utils.validators import AbsentMembersModel, PlainTextModel, ResponseDatetime, ResponseModel

if TYPE_CHECKING:
    from app.backend.auth.context import AuthContext


#: Response header of POST /observations/create: the answer is the observation an earlier request with the same
#: Idempotency-Key created (API.md "Creating an observation")
IDEMPOTENCY_REPLAYED = "Idempotency-Replayed"
CREATE_OBSERVATION_HEADERS = {
    IDEMPOTENCY_REPLAYED: header("true when the answer is the observation an earlier request with this Idempotency-Key "
                                 "created (nothing was written again); absent otherwise"),
}


class ReportTypeChoice(ResponseModel):
    """One observation report type, for a select in the web UI"""
    value: str = Field(description="Value to send as report_type")
    label: str = Field(description="Ukrainian name")
    description: str = Field(description="Ukrainian description")


class MessageResponse(ResponseModel):  # TODO: i think we need make it global accessible to other routes and use it
    """Generic message response"""

    message: str = Field(description="Response message")


class ObservationFrequencyResponse(ResponseModel):
    """One frequency band of an observation (MHz)"""
    model_config = ConfigDict(from_attributes=True)

    id: int
    observation_id: int
    kind: str
    link_group: Optional[int] = None
    frequency_min: Decimal
    frequency_max: Decimal
    frequency_center: Decimal
    bandwidth: Optional[Decimal] = None
    is_deleted: bool
    created_at: ResponseDatetime
    updated_at: ResponseDatetime


class ObservationWithMedia(PlainTextModel, AbsentMembersModel):
    """Observation with attached media file IDs (absent without media.view at its post)"""
    model_config = ConfigDict(from_attributes=True)
    absent_members = frozenset({"media_ids"})

    id: int
    user_id: int
    post_id: int
    signal_type_id: int
    observed_at: ResponseDatetime
    duration_seconds: Optional[int] = None
    comment: Optional[str] = None
    status: str
    confidence_level: str
    is_deleted: bool
    created_at: ResponseDatetime
    updated_at: ResponseDatetime
    disappeared_at: Optional[ResponseDatetime] = None
    disappeared_by: Optional[int] = None
    media_ids: Optional[List[int]] = Field(
        default=None,
        description="Ids of the attached, not archived media files. Absent (never null) where media.view is not in "
                    "effect at the observation's post; [] for an observation without files")
    tag_ids: List[int] = Field(default=[])
    # Active bands only; archived ones: GET /observations/{id}/frequencies?include_deleted=true
    frequencies: List[ObservationFrequencyResponse] = Field(default=[])

    # Nested projections named after the ORM relationships
    tags: List[TagBriefResponse] = Field(default=[])
    user: UserPublicResponse
    disappeared_by_user: Optional[UserPublicResponse] = None

    # Where the post was when the observation was created (observation_units), with today's names
    corps: Optional[UnitRefResponse] = Field(default=None, description="Corps of the post when the observation was created; null: outside any corps")
    brigade: Optional[UnitRefResponse] = Field(default=None, description="Brigade of the post when the observation was created; null: outside any brigade")


async def observations_to_response(session: AsyncSession, auth: "AuthContext",
                                   observations: Iterable[Observation]) -> List[ObservationWithMedia]:
    """Observation answers with their recorded units (one query for a page); the observations come with the
    relationships of OBSERVATION_LOAD_OPTIONS. media_ids only where media.view is in effect at the observation's post
    (the posts computed once for the page), absent elsewhere"""
    observations = list(observations)
    units = await recorded_units(session, (observation.id for observation in observations))
    media_posts = auth.posts_with(Permissions.MEDIA_VIEW)    # None: every post

    def ref(observation_id: int, kind: ScopeGroupKind) -> Optional[UnitRefResponse]:
        unit = units.get(observation_id, {}).get(kind.value)
        return UnitRefResponse(id=unit[0], name=unit[1]) if unit else None

    def answer(observation: Observation) -> ObservationWithMedia:
        update: Dict[str, Any] = {"corps": ref(observation.id, ScopeGroupKind.CORPS),
                  "brigade": ref(observation.id, ScopeGroupKind.BRIGADE)}
        if media_posts is not None and observation.post_id not in media_posts:
            update["media_ids"] = None
        return ObservationWithMedia.model_validate(observation).model_copy(update=update)

    return [answer(observation) for observation in observations]
