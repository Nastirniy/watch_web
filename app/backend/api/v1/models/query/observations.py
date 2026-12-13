"""
ObservationFilterParams - Strongly typed filter parameters for Observation
All fields visible and documented in FastAPI /docs
"""

from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.enums.errors import FieldErrorCode
from app.backend.enums.general import ConfidenceLevel, FrequencyKind, ObservationStatus, TagMatch, UnitPlacement
from app.backend.errors.coded import invalid
from app.backend.utils.validators import SecurityValidators, UtcDatetime

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
ObservationSortField = Literal["id", "observed_at", "created_at", "updated_at", "status", "post_id", "frequency_center"]


class ObservationFilterParams(BaseFilterParams):
    """Filter parameters for Observation search"""

    # --- ID Filters ---
    sort_by: Optional[ObservationSortField] = Field(default=None, description="Field to sort by")

    id: Optional[int] = Field(default=None, description="Exact observation ID")
    user_ids: Optional[List[int]] = Field(default=None, description="Any of these users: ?user_ids=1&user_ids=2")
    post_ids: Optional[List[int]] = Field(default=None, description="Any of these posts: ?post_ids=1&post_ids=2. A post where observation.view is not in effect is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    signal_type_ids: Optional[List[int]] = Field(default=None, description="Any of these signal types: ?signal_type_ids=1&signal_type_ids=2")
    corps_ids: Optional[List[int]] = Field(default=None, description="Observations of any of these corps, their brigades included (see placement); an id of another kind gives nothing. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    brigade_ids: Optional[List[int]] = Field(default=None, description="Observations of any of these brigades (see placement); an id of another kind gives nothing. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    place_ids: Optional[List[int]] = Field(default=None, description="Observations of posts bound to any of these places or to a place under them (an oblast stands for its settlements, Kyiv for its districts), by the place the post has now (not placement). Ids that are not places only narrow the answer: never an error")
    placement: UnitPlacement = Field(default=UnitPlacement.RECORDED, description="Which unit corps_ids / brigade_ids match: recorded (where the post was when the observation was created) or current (where the post is now, archived posts left out). Not a time filter. With recorded, a unit is also within your rights when it is recorded on an observation you can read (a unit your post has left)")

    # --- Status ---
    statuses: Optional[List[ObservationStatus]] = Field(default=None, description="Any of these statuses: ?statuses=active&statuses=disappeared")
    confidence_level: Optional[ConfidenceLevel] = Field(default=None, description="Confidence level")

    # --- Frequency bands (all conditions must hold for the same active band) ---
    frequency_kind: Optional[FrequencyKind] = Field(default=None, description="Band kind: rc or video")
    frequency_center_from: Optional[Decimal] = Field(default=None, description="Band center frequency min (MHz)")
    frequency_center_to: Optional[Decimal] = Field(default=None, description="Band center frequency max (MHz)")
    bandwidth_from: Optional[Decimal] = Field(default=None, description="Bandwidth min (MHz)")
    bandwidth_to: Optional[Decimal] = Field(default=None, description="Bandwidth max (MHz)")

    # --- Date Range (observed_at) ---
    observed_at_from: Optional[UtcDatetime] = Field(default=None, description="Observed after (ISO datetime)")
    observed_at_to: Optional[UtcDatetime] = Field(default=None, description="Observed before (ISO datetime)")

    # --- Relative Date (alternative to observed_at range) ---
    last_n_days: Optional[int] = Field(
        default=None, ge=1, le=365,
        description="Observed in the last N days (today in UTC counts as one); not together with observed_at_from / observed_at_to")

    # --- Created/Updated Range ---
    created_at_from: Optional[UtcDatetime] = Field(default=None, description="Created after")
    created_at_to: Optional[UtcDatetime] = Field(default=None, description="Created before")
    updated_at_from: Optional[UtcDatetime] = Field(default=None, description="Last changed at or after (ISO datetime)")
    updated_at_to: Optional[UtcDatetime] = Field(default=None, description="Last changed at or before (ISO datetime)")

    # --- Disappeared ---
    disappeared_at_from: Optional[UtcDatetime] = Field(
        default=None, description="Disappeared at or after (ISO datetime); observations that have not disappeared are left out")
    disappeared_at_to: Optional[UtcDatetime] = Field(
        default=None, description="Disappeared at or before (ISO datetime); observations that have not disappeared are left out")
    is_disappeared: Optional[bool] = Field(default=None, description="True=disappeared, False=not disappeared")
    disappeared_by_ids: Optional[List[int]] = Field(
        default=None, description="Marked disappeared by any of these users: ?disappeared_by_ids=1&disappeared_by_ids=2")

    # --- Duration ---
    duration_from: Optional[int] = Field(default=None, ge=0, description="Duration min (seconds)")
    duration_to: Optional[int] = Field(default=None, ge=0, description="Duration max (seconds)")

    # --- Text Search ---
    comment_contains: Optional[str] = Field(default=None, max_length=100, description="Comment contains text")

    # --- Tags ---
    tag_ids: Optional[List[int]] = Field(default=None, description="Tag ids: ?tag_ids=1&tag_ids=2; tag_match says whether any or all of them")
    tag_match: TagMatch = Field(default=TagMatch.ANY, description="any: observations with at least one of tag_ids; all: with every one of them")

    # --- Soft Delete ---
    include_deleted: bool = Field(default=False, description="Include archived records (requires observation.archive held anywhere; archived rows only at the posts where it is in effect)")

    @field_validator("last_n_days")
    @classmethod
    def last_n_days_alone(cls, value: Optional[int], info: ValidationInfo) -> Optional[int]:
        """A relative period next to an absolute bound would drop one of them unnoticed"""
        if value is not None and (info.data.get("observed_at_from") or info.data.get("observed_at_to")):
            raise invalid(FieldErrorCode.DATE_FILTERS_CONFLICT)
        return value

    @field_validator("comment_contains")
    @classmethod
    def comment_text(cls, value: Optional[str]) -> Optional[str]:
        """The free-text rule, as in the report body"""
        return SecurityValidators.plain_text(value, max_length=100) if value is not None else value


class ObservationFrequencyListParams(BaseModel):
    """Query parameters of GET /observations/{observation_id}/frequencies"""

    include_deleted: bool = Field(
        default=False,
        description="Also archived bands, and bands of an archived observation (requires observation.archive)"
    )
