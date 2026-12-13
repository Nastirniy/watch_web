"""
PlaceFilterParams - Strongly typed filter parameters for the places dictionary
"""

from typing import List, Literal, Optional

from pydantic import Field, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.enums.general import PlaceCategory, PlaceLevel
from app.backend.utils.validators import SecurityValidators

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
PlaceSortField = Literal["id", "name", "level", "created_at", "updated_at"]

SEARCH_MIN_LENGTH = 2


class PlaceChildrenParams(BaseFilterParams):
    """Query of the children of a place"""

    sort_by: Optional[PlaceSortField] = Field(default=None, description="Field to sort by (default: name)")
    include_deleted: bool = Field(default=False, description="Include archived places (requires place.archive held anywhere)")


class PlaceFilterParams(PlaceChildrenParams):
    """Filter parameters for the places search"""

    q: Optional[str] = Field(default=None, min_length=SEARCH_MIN_LENGTH, max_length=100, description="Name search, at least 2 characters: the case and the apostrophe variants do not matter. Without sort_by the places whose name starts with it come first, then the rest, settlements before hromadas, raions and oblasts. Latin names are never transliterated")
    level: Optional[PlaceLevel] = Field(default=None, description="Exact level")
    category: Optional[PlaceCategory] = Field(default=None, description="Exact category letter of the codifier")
    parent_id: Optional[int] = Field(default=None, description="The children of this place")
    place_ids: Optional[List[int]] = Field(default=None, description="These places and everything under them (any level)")

    @field_validator("q")
    @classmethod
    def search_text(cls, value: Optional[str]) -> Optional[str]:
        """The free-text rule (single line)"""
        return SecurityValidators.plain_text(value, max_length=100) if value is not None else value
