from decimal import Decimal
from typing import Annotated, Optional, Self

from pydantic import Field, field_validator, model_validator

from app.backend.enums.errors import FieldErrorCode
from app.backend.errors.coded import invalid
from app.backend.utils.validators import SecureBaseModel, SecurityValidators, not_null

# The bounding box of Ukraine, as the coordinates file of the places tool is checked
Latitude = Annotated[Decimal, Field(ge=43, le=53, max_digits=9, decimal_places=6)]
Longitude = Annotated[Decimal, Field(ge=21, le=41, max_digits=9, decimal_places=6)]


def _name(value: str) -> str:
    text = SecurityValidators.plain_text(value, max_length=255)
    if not text:
        raise invalid(FieldErrorCode.VALUE_EMPTY)
    return text


class PlaceCreate(SecureBaseModel):
    """A settlement added by hand"""
    name: str = Field(min_length=1, max_length=255, description="Name of the settlement")
    parent_id: Optional[int] = Field(default=None, gt=0, description="The hromada or raion it lies in (422 place_parent_level for another level); null: no parent")
    latitude: Optional[Latitude] = Field(default=None, description="Latitude of the settlement, 43 to 53 (with longitude)")
    longitude: Optional[Longitude] = Field(default=None, description="Longitude of the settlement, 21 to 41 (with latitude)")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _name(value)

    @model_validator(mode="after")
    def coordinates_together(self) -> Self:
        if (self.latitude is None) != (self.longitude is None):
            raise invalid(FieldErrorCode.PLACE_COORDINATES_PAIR)
        return self


class PlaceUpdate(SecureBaseModel):
    """Change of a place added by hand: only the fields sent are changed"""
    name: Optional[str] = Field(default=None, min_length=1, max_length=255, description="New name")
    parent_id: Optional[int] = Field(default=None, gt=0, description="New parent (a hromada or raion); null: no parent")
    latitude: Optional[Latitude] = Field(default=None, description="New latitude, with longitude; null with null longitude clears both")
    longitude: Optional[Longitude] = Field(default=None, description="New longitude, with latitude")

    _not_null = not_null("name")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: Optional[str]) -> Optional[str]:
        return _name(value) if value is not None else value

    @model_validator(mode="after")
    def coordinates_together(self) -> Self:
        sent = {"latitude", "longitude"} & self.model_fields_set
        if sent and sent != {"latitude", "longitude"}:
            raise invalid(FieldErrorCode.PLACE_COORDINATES_PAIR)
        if (self.latitude is None) != (self.longitude is None):
            raise invalid(FieldErrorCode.PLACE_COORDINATES_PAIR)
        return self


class PlaceMerge(SecureBaseModel):
    """Merge of a place added by hand into another place"""
    target_id: int = Field(gt=0, description="The place that takes the posts of this one")
