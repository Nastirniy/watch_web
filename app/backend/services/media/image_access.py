"""Whether a public media image may still be served: the one rule behind GET /internal/media-images/{media_id}.

A public /media-images/ URL is a signed, expiring capability (imgproxy checks the signature and exp:); its media id is
the first signed option (services/media/urls.py). A link stops with its media (owner, 2026-12-15): served while the
media row exists and is not archived, refused otherwise, and served again after a restore while it has not expired.
Nothing else is asked: who handed the link out and whether they still may add media there is not checked (a link
lives until its expiry), nor the state of the observation or the post.
"""
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.models.media import MediaFile
from app.backend.utils.columns import not_archived

# media_files.id is INTEGER: an id outside it names no row (and is never bound, a driver may refuse it)
MAX_MEDIA_ID = 2 ** 31 - 1


async def media_is_live(session: AsyncSession, media_id: int) -> bool:
    """True while the media row exists and is not archived"""
    if not 0 < media_id <= MAX_MEDIA_ID:
        return False
    found = (await session.exec(
        select(col(MediaFile.id)).where(col(MediaFile.id) == media_id, not_archived(MediaFile))
    )).first()
    return found is not None
