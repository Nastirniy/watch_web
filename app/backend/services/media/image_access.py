"""Whether a public media image may still be served: the one rule behind GET /internal/media-images/{media_id}.

A public /media-images/ URL is a signed, expiring capability (imgproxy checks the signature and exp:); its media id is
the first signed option (services/media/urls.py). A link stops with its media (owner, 2026-12-15): served while the
media row exists and is not archived, refused otherwise, and served again after a restore while it has not expired.
Nothing else is asked: who handed the link out and whether they still may add media there is not checked (a link
lives until its expiry), nor the state of the observation or the post.

The signature is checked first, without the database (link_is_signed): nginx reads the id from the URI before
imgproxy checks anything, so without it a forged URI with any id would tell anyone who completes the TLS handshake
which media ids are live (imgproxy's 403 for a live one, 404 for a gone one) and cost a database read per id. A
forged URI and a gone media answer the same 404, and only a holder of a link learns that its media is gone.
"""
import hmac

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.models.media import MediaFile
from app.backend.services.media.imgproxy import ImgproxySigner
from app.backend.utils.columns import not_archived

# The request line's URI of the public image, which nginx passes to the check (nginx-app.conf, /_media_image_auth)
MEDIA_IMAGE_URI_HEADER = "X-Media-Image-Uri"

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


def link_is_signed(signer: ImgproxySigner, public_prefix: str, uri: str, media_id: int) -> bool:
    """True when uri is <public_prefix>/<signature>/cb:<media_id>[-...]/... with the signature the API would give
    the path after it (the signer of services/media/urls.py; "unsafe" without a key, as imgproxy then accepts)"""
    prefix = public_prefix.rstrip("/") + "/"
    if not uri.startswith(prefix):
        return False
    signature, slash, rest = uri[len(prefix):].partition("/")
    path = slash + rest
    named = f"/cb:{media_id}"
    if not signature or not (path.startswith(named + "/") or path.startswith(named + "-")):
        return False
    return hmac.compare_digest(signer.sign(path).encode("ascii"), signature.encode("ascii", "replace"))
