"""
MediaFilterParams - Strongly typed filter parameters for MediaFile
"""

from typing import List, Literal, Optional

from pydantic import Field, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.enums.general import MediaType, ThumbnailStatus, UnitPlacement
from app.backend.utils.validators import UtcDatetime

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
MediaSortField = Literal["id", "original_filename", "file_size", "media_type", "uploaded_at", "observation_id",
                         "duration_seconds"]

# An ffprobe codec name (h264, pcm_s16le): a grammar of its own, not free text
CODEC_NAME = r"^[a-z0-9_]{1,64}$"


class MediaFilterParams(BaseFilterParams):
    """Filter parameters for MediaFile search"""

    sort_by: Optional[MediaSortField] = Field(default=None, description="Field to sort by")

    id: Optional[int] = Field(default=None, description="Exact media ID")
    observation_ids: Optional[List[int]] = Field(default=None, description="Media of any of these observations: ?observation_ids=1&observation_ids=2 (only narrows: an id outside your rights gives nothing)")
    post_ids: Optional[List[int]] = Field(default=None, description="Media of observations of any of these posts: ?post_ids=1&post_ids=2. A post where media.view is not in effect is outside your rights. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    user_ids: Optional[List[int]] = Field(default=None, description="Media uploaded by any of these users: ?user_ids=1&user_ids=2")
    corps_ids: Optional[List[int]] = Field(default=None, description="Media of observations of any of these corps, their brigades included (see placement); an id of another kind gives nothing. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    brigade_ids: Optional[List[int]] = Field(default=None, description="Media of observations of any of these brigades (see placement); an id of another kind gives nothing. Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
    place_ids: Optional[List[int]] = Field(default=None, description="Media of observations of posts bound to any of these places or to a place under them, by the place the post has now (not placement). Ids that are not places only narrow the answer: never an error")
    placement: UnitPlacement = Field(default=UnitPlacement.RECORDED, description="Which unit corps_ids / brigade_ids match: recorded (where the post was when the observation was created) or current (where the post is now, archived posts left out). Not a time filter. With recorded, a unit is also within your rights when it is recorded on an observation with a media file this list shows (a unit your post has left)")
    original_filename_contains: Optional[str] = Field(default=None, max_length=100, description="Filename contains text")
    media_type: Optional[MediaType] = Field(default=None, description="Media type")
    mime_type: Optional[str] = Field(default=None, description="Content type of the stored file, any case, parameters ignored. Files are stored under their format's canonical name: a value matches that name and itself (video/x-matroska finds files stored as video/matroska and any file still stored as video/x-matroska)")
    file_extension: Optional[str] = Field(default=None, max_length=11, description="File extension, with or without the dot, any case: png, .png, PNG")
    file_size_from: Optional[int] = Field(default=None, ge=0, description="File size min (bytes)")
    file_size_to: Optional[int] = Field(default=None, ge=0, description="File size max (bytes)")
    width_from: Optional[int] = Field(default=None, ge=0, description="Width min (pixels)")
    width_to: Optional[int] = Field(default=None, ge=0, description="Width max (pixels)")
    height_from: Optional[int] = Field(default=None, ge=0, description="Height min (pixels)")
    height_to: Optional[int] = Field(default=None, ge=0, description="Height max (pixels)")
    duration_from: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False, description="Duration min (seconds); media without a duration (images, not yet probed) are left out")
    duration_to: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False, description="Duration max (seconds); media without a duration (images, not yet probed) are left out")
    video_codec: Optional[str] = Field(default=None, max_length=64, pattern=CODEC_NAME, description="Video codec, exact (the ffprobe codec name, lower-case letters, digits and underscore: h264, hevc, vp9)")
    audio_codec: Optional[str] = Field(default=None, max_length=64, pattern=CODEC_NAME, description="Audio codec, exact (the ffprobe codec name, lower-case letters, digits and underscore: aac, opus, pcm_s16le)")
    has_thumbnail: Optional[bool] = Field(default=None, description="thumbnail_status is ready: images within imgproxy's render limit, videos once the poster is ready")
    thumbnail_status: Optional[ThumbnailStatus] = Field(default=None, description="The thumbnail_status of the items: ready, pending, processing, failed or unsupported")
    file_hash: Optional[str] = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$", description="SHA-256 of the file, 64 hex digits, either case, exact")
    uploaded_at_from: Optional[UtcDatetime] = Field(default=None, description="Uploaded after")
    uploaded_at_to: Optional[UtcDatetime] = Field(default=None, description="Uploaded before")
    include_deleted: bool = Field(default=False, description="Include archived media (requires media.archive held anywhere; archived media only at the posts where it is in effect); media of archived observations are never listed")

    @field_validator("file_hash")
    @classmethod
    def stored_hash(cls, value: Optional[str]) -> Optional[str]:
        """Hashes are stored in lower case"""
        return value.lower() if value is not None else value

    @field_validator("file_extension")
    @classmethod
    def stored_extension(cls, value: Optional[str]) -> Optional[str]:
        """Files keep their extension as .ext in lower case"""
        if value is None or not value.strip(".").strip():
            return None
        return "." + value.strip().lstrip(".").lower()
