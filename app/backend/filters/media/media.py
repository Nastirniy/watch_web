"""
MediaFilterService - Filter service for MediaFile entity
"""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, FrozenSet, Iterable, List, Optional, Union

from pydantic import BaseModel
from sqlalchemy import and_, case
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select

from app.backend.config import settings
from app.backend.enums.general import MediaType, PosterStatus, ThumbnailStatus, UnitPlacement
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.models.post import Post
from app.backend.services.files.formats import canonical_essence, normalise_content_type
from app.backend.services.places.area import posts_in_area
from app.backend.utils.columns import QueryT, mapped_attribute, not_archived


@dataclass(frozen=True, kw_only=True)
class MediaCriteria(ListCriteria):
    """What MediaFilterService filters by; each API version converts its query model into it"""
    id: Optional[int] = None
    observation_ids: Optional[List[int]] = None
    post_ids: Optional[List[int]] = None    # the route turns them into access_post_ids (resolve_scope_many)
    user_ids: Optional[List[int]] = None
    corps_ids: Optional[List[int]] = None   # the route turns units into unit_condition (services/scope/units.py)
    brigade_ids: Optional[List[int]] = None
    place_ids: Optional[List[int]] = None   # the place of the observation's post now (services/places/area.py)
    placement: UnitPlacement = UnitPlacement.RECORDED
    original_filename_contains: Optional[str] = None
    media_type: Optional[MediaType] = None
    mime_type: Optional[str] = None
    file_extension: Optional[str] = None
    file_size_from: Optional[int] = None
    file_size_to: Optional[int] = None
    width_from: Optional[int] = None
    width_to: Optional[int] = None
    height_from: Optional[int] = None
    height_to: Optional[int] = None
    duration_from: Optional[float] = None
    duration_to: Optional[float] = None
    video_codec: Optional[str] = None
    audio_codec: Optional[str] = None
    has_thumbnail: Optional[bool] = None
    thumbnail_status: Optional[ThumbnailStatus] = None
    file_hash: Optional[str] = None
    uploaded_at_from: Optional[datetime] = None
    uploaded_at_to: Optional[datetime] = None
    include_deleted: bool = False


class MediaFilterService(SimpleFilterEngine[MediaCriteria]):
    """Filter service for MediaFile entity"""

    MODEL = MediaFile
    CRITERIA = MediaCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "original_filename", "file_size", "media_type", "uploaded_at", "observation_id",
                       "duration_seconds"]

    @staticmethod
    def _apply_mime_type(query: QueryT, value: Optional[str]) -> QueryT:
        """The parsed value and its canonical name ('Video/X-Matroska' -> video/x-matroska or video/matroska): rows
        hold canonical names since migration 032, and a row 032 left as it was (an alias on a file of another format,
        an administrator's own spelling) stays findable by its own name; a malformed value as given (matches nothing)"""
        if value is None:
            return query
        essence = normalise_content_type(value)
        if essence is None:
            return query.where(col(MediaFile.mime_type) == value)
        return query.where(col(MediaFile.mime_type).in_(sorted({essence, canonical_essence(essence)})))

    @staticmethod
    def thumbnail_status_expression() -> ColumnElement:
        """MediaFile.thumbnail_status in SQL: images are ready unless imgproxy refuses them as too large (the rule of
        MediaFile.too_large_to_render, an unknown size counts as renderable), videos follow the poster job (no status
        or an unknown one: pending), anything else is unsupported"""
        width, height = col(MediaFile.width), col(MediaFile.height)
        too_large = and_(
            width.is_not(None), width > 0,
            height.is_not(None), height > 0,
            width * height > settings.storage.imgproxy.max_src_resolution_mp * 1_000_000,
        )
        poster = case(
            {
                PosterStatus.READY.value: ThumbnailStatus.READY.value,
                PosterStatus.PROCESSING.value: ThumbnailStatus.PROCESSING.value,
                PosterStatus.FAILED.value: ThumbnailStatus.FAILED.value,
                PosterStatus.UNSUPPORTED.value: ThumbnailStatus.UNSUPPORTED.value,
            },
            value=MediaFile.poster_status,
            else_=ThumbnailStatus.PENDING.value,
        )
        return case(
            (col(MediaFile.media_type) == MediaType.IMAGE.value,
             case((too_large, ThumbnailStatus.UNSUPPORTED.value), else_=ThumbnailStatus.READY.value)),
            (col(MediaFile.media_type) == MediaType.VIDEO.value, poster),
            else_=ThumbnailStatus.UNSUPPORTED.value,
        )

    @classmethod
    def _apply_thumbnail(cls, query: QueryT, params: MediaCriteria) -> QueryT:
        """has_thumbnail: thumbnail_status is ready (or not); thumbnail_status: exactly that status"""
        status = cls.thumbnail_status_expression()
        if params.has_thumbnail is not None:
            ready = ThumbnailStatus.READY.value
            query = query.where(status == ready if params.has_thumbnail else status != ready)
        return cls._apply_exact(query, status, params.thumbnail_status)

    @classmethod
    def _apply_scope(
        cls,
        query: QueryT,
        params: MediaCriteria,
        access_post_ids: Optional[Iterable[int]],
        archived_post_ids: Optional[FrozenSet[int]],
        *,
        unit_condition: Optional[ColumnElement],
    ) -> QueryT:
        """Archived media only on include_deleted, and then only at archived_post_ids (None: every post); media of an
        archived observation never (the media routes answer 404 for it); the post scope through the observation's
        post_id"""
        query = query.join(Observation, col(MediaFile.observation_id) == col(Observation.id))
        query = cls._apply_soft_delete(query, params, col(Observation.post_id), archived_post_ids)
        query = query.where(not_archived(Observation))
        if access_post_ids is not None:
            query = query.where(col(Observation.post_id).in_(list(access_post_ids)))
        if unit_condition is not None:   # corps_ids / brigade_ids with placement, on the observation
            query = query.where(unit_condition)
        if params.place_ids:
            query = query.where(col(Observation.post_id).in_(select(Post.id).where(posts_in_area(params.place_ids))))
        return query

    @classmethod
    def _apply_fields(cls, query: QueryT, params: MediaCriteria) -> QueryT:
        """The conditions on the media row itself, the same for the list and the count"""
        query = cls._apply_exact(query, col(MediaFile.id), params.id)
        query = cls._apply_in_list(query, col(MediaFile.observation_id), params.observation_ids)
        query = cls._apply_in_list(query, col(MediaFile.user_id), params.user_ids)
        query = cls._apply_contains(query, col(MediaFile.original_filename), params.original_filename_contains)
        query = cls._apply_exact(query, col(MediaFile.media_type), params.media_type)
        query = cls._apply_mime_type(query, params.mime_type)
        query = cls._apply_exact(query, col(MediaFile.file_extension), params.file_extension)
        query = cls._apply_exact(query, col(MediaFile.file_hash), params.file_hash)
        query = cls._apply_range(query, col(MediaFile.file_size), params.file_size_from, params.file_size_to)
        query = cls._apply_range(query, col(MediaFile.width), params.width_from, params.width_to)
        query = cls._apply_range(query, col(MediaFile.height), params.height_from, params.height_to)
        query = cls._apply_range(query, col(MediaFile.duration_seconds), params.duration_from, params.duration_to)
        query = cls._apply_exact(query, col(MediaFile.video_codec), params.video_codec)
        query = cls._apply_exact(query, col(MediaFile.audio_codec), params.audio_codec)
        query = cls._apply_range(query, col(MediaFile.uploaded_at), params.uploaded_at_from, params.uploaded_at_to)
        return cls._apply_thumbnail(query, params)

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[MediaCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None,
        archived_post_ids: Optional[FrozenSet[int]] = None,
        *,
        unit_condition: Optional[ColumnElement],
    ) -> QueryT:
        """Apply all filters from MediaCriteria. archived_post_ids: with include_deleted, the posts whose archived
        media are shown (None: every post)"""
        params = cls.criteria(params)
        query = query.options(selectinload(mapped_attribute(MediaFile.user)))

        query = cls._apply_scope(query, params, access_post_ids, archived_post_ids, unit_condition=unit_condition)

        query = cls._apply_fields(query, params)

        query = cls._apply_sorting(query, params)
        query = cls._apply_pagination(query, params)

        return query

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[MediaCriteria, BaseModel],
        access_post_ids: Optional[Iterable[int]] = None,
        archived_post_ids: Optional[FrozenSet[int]] = None,
        *,
        unit_condition: Optional[ColumnElement],
    ) -> QueryT:
        """Apply filters without pagination"""
        params = cls.criteria(params)
        query = cls._apply_scope(query, params, access_post_ids, archived_post_ids, unit_condition=unit_condition)

        query = cls._apply_fields(query, params)

        return query
