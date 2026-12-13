from typing import Optional, Self, Union

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from app.backend.enums.errors import FieldErrorCode
from app.backend.errors.coded import invalid
from app.backend.utils.validators import SecurityValidators


def _required_text(value: str, max_length: int) -> str:
    """A required single-line plain text (SecurityValidators.plain_text); spaces alone would store an empty value, so
    they are rejected"""
    value = SecurityValidators.plain_text(value, max_length=max_length)
    if not value:
        raise invalid(FieldErrorCode.VALUE_EMPTY)
    return value


def _optional_text(value: Optional[str], field: Optional[str]) -> Optional[str]:
    """description: multi-line plain text up to 1000 characters; region and city: single-line up to 255"""
    if value is None:
        return value
    if field == "description":
        return SecurityValidators.plain_text(value, max_length=1000, multiline=True)
    return SecurityValidators.plain_text(value, max_length=255)


# The place fields of a request (place_id, place_text, place_parent_id): the route turns them into the post's place_id and
# never lets them reach the Post row or the move check (Post has no such attributes)
PLACE_FIELDS = frozenset({"place_id", "place_text", "place_parent_id"})


def _place_text(value: Optional[str]) -> Optional[str]:
    """place_text: single-line plain text, at least one character after the strip"""
    return None if value is None else _required_text(value, max_length=255)


class PostCreate(BaseModel):
    """Create post with proper validation matching DB constraints"""

    name: str = Field(min_length=1, max_length=255, description="Post name")
    code: str = Field(min_length=1, max_length=50, description="Post code (unique)")
    description: Optional[str] = Field(None, max_length=1000, description="Post description")
    region: Optional[str] = Field(None, max_length=255, description="Post region: text only, stored as sent and never used for the place; use place_id or place_text", json_schema_extra={"deprecated": True})
    city: Optional[str] = Field(None, max_length=255, description="Post city: text only, stored as sent and never used for the place; use place_id or place_text", json_schema_extra={"deprecated": True})
    group_id: Optional[int] = Field(default=None, gt=0, description="Scope group the post sits in; null: directly under the root")
    place_id: Optional[int] = Field(default=None, gt=0, description="The place of the post (GET /places). Exactly one of place_id and place_text is required (422 place_required, place_conflict). An archived place answers 409 place_archived")
    place_text: Optional[str] = Field(default=None, max_length=255, description="The place typed by name: one live place with this name (the apostrophe variants and the case do not matter) is used, several answer 409 place_ambiguous with the candidates, none creates a settlement (needs place.create where the post is created, 403 permission_required_for_action) and binds the post to it. Latin names are never transliterated")
    place_parent_id: Optional[int] = Field(default=None, gt=0, description="With place_text only: a hromada or raion that narrows the match and is the parent of a place created from the text (422 place_parent_level for another level)")

    @field_validator('name', 'code')
    @classmethod
    def validate_required_fields(cls, v: str) -> str:
        """Validate and sanitize required string fields"""
        return _required_text(v, max_length=255)

    @field_validator('description', 'region', 'city')
    @classmethod
    def validate_optional_fields(cls, v: Optional[str], info: ValidationInfo) -> Optional[str]:
        """Plain text: description multi-line, region and city single-line"""
        return _optional_text(v, info.field_name)

    @field_validator('place_text')
    @classmethod
    def validate_place_text(cls, v: Optional[str]) -> Optional[str]:
        return _place_text(v)

    @model_validator(mode='after')
    def one_place(self) -> Self:
        """The place is required: exactly one of place_id and place_text"""
        _check_places(self.place_id, self.place_text, self.place_parent_id, required=True)
        return self


class PostUpdate(BaseModel):
    """Update post with proper validation matching DB constraints"""

    name: Optional[str] = Field(None, min_length=1, max_length=255, description="Post name")
    code: Optional[str] = Field(None, min_length=1, max_length=50, description="Post code (unique)")
    description: Optional[str] = Field(None, max_length=1000, description="Post description")
    region: Optional[str] = Field(None, max_length=255, description="Post region: text only, stored as sent and never used for the place; use place_id or place_text", json_schema_extra={"deprecated": True})
    city: Optional[str] = Field(None, max_length=255, description="Post city: text only, stored as sent and never used for the place; use place_id or place_text", json_schema_extra={"deprecated": True})
    is_active: Optional[bool] = None
    group_id: Optional[int] = Field(default=None, gt=0, description="Scope group the post sits in; null: directly under the root")
    expected_group_id: Optional[int] = Field(default=None, gt=0, description="With group_id: the group the post sits in as the client read it; null: directly under the root. Presence counts. Required for a move: missing or out of date answers 409 move_conflict. Without group_id it is not read")
    place_id: Optional[int] = Field(default=None, gt=0, description="Bind the post to this place (null is refused: a post keeps a place). At most one of place_id and place_text; neither leaves the place as it is. An archived place answers 409 place_archived when it would change the place. With a move that has to wait, the place counts as another change: 422 move_not_alone")
    place_text: Optional[str] = Field(default=None, max_length=255, description="The place typed by name, as in POST /posts")
    place_parent_id: Optional[int] = Field(default=None, gt=0, description="With place_text only, as in POST /posts")
    force: bool = Field(default=False, description="With a move: run it at once even with uploads running below the node; they continue at the new place. Without uploads, and without a move, it changes nothing")

    # Validators do not run on the default, so None here is an explicit null for a NOT NULL column
    @field_validator('name', 'code')
    @classmethod
    def validate_name(cls, v: Optional[str]) -> str:
        """Validate and sanitize name and code fields; omit the field to keep the current value"""
        if v is None:
            raise invalid(FieldErrorCode.VALUE_NULL)
        return _required_text(v, max_length=255)

    @field_validator('is_active')
    @classmethod
    def validate_is_active(cls, v: Optional[bool]) -> bool:
        if v is None:
            raise invalid(FieldErrorCode.VALUE_NULL)
        return v

    @field_validator('description', 'region', 'city')
    @classmethod
    def validate_optional_fields(cls, v: Optional[str], info: ValidationInfo) -> Optional[str]:
        """Plain text: description multi-line, region and city single-line"""
        return _optional_text(v, info.field_name)

    @field_validator('place_id', 'place_text')
    @classmethod
    def validate_place(cls, v: Union[int, str, None], info: ValidationInfo) -> Union[int, str]:
        """Validators do not run on the default, so None here is an explicit null for a place the post must keep: omit
        the field instead"""
        if v is None:
            raise invalid(FieldErrorCode.VALUE_NULL)
        return _required_text(v, max_length=255) if isinstance(v, str) else v

    @model_validator(mode='after')
    def one_place(self) -> Self:
        """At most one of place_id and place_text"""
        _check_places(self.place_id, self.place_text, self.place_parent_id, required=False)
        return self


def _check_places(place_id: Optional[int], place_text: Optional[str], place_parent_id: Optional[int],
                  required: bool) -> None:
    """The place fields of a request: at most one of place_id and place_text (exactly one when required), and
    place_parent_id only with place_text"""
    if place_id is not None and place_text is not None:
        raise invalid(FieldErrorCode.PLACE_CONFLICT)
    if required and place_id is None and place_text is None:
        raise invalid(FieldErrorCode.PLACE_REQUIRED)
    if place_parent_id is not None and place_text is None:
        raise invalid(FieldErrorCode.PLACE_PARENT_NEEDS_TEXT)
