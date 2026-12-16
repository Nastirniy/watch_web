"""The check nginx makes before it serves a public media image.

GET /internal/media-images/{media_id}: nginx asks it with auth_request (nginx-app.conf, location /_media_image_auth)
for every /media-images/ request, with the media id it read from the signed URL and that URL in the header
X-Media-Image-Uri, and keeps the answer 30 s per URL. 204 while the URL carries the API's signature and its media is
live; 404 media_not_found for a URL without that signature (checked first, no database read), and for an archived,
unknown or out-of-range id (services/media/image_access.py: the owner's rule of 2026-12-15).

No token and no require(): the subrequest carries no Authorization (nginx clears it) and the signed URL is the
capability. The answer says only whether a link of that media works: no body, nothing of the row. No location a
client reaches claims the path (tests/infra/test_nginx_conf.py), so only nginx asks it; a process that reaches the
API port itself learns no more than which media ids exist and are not archived. Outside the versions and the OpenAPI
documents, like the problem pages: it is nginx's, never the web client's.
"""
from typing import Annotated, Optional

from fastapi import APIRouter, Header, Response

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.shared.openapi_docs import empty_response
from app.backend.config import settings
from app.backend.enums.errors import ErrorCode
from app.backend.enums.routes import SystemRoutes
from app.backend.errors.openapi import problems
from app.backend.errors.problems import ApiError
from app.backend.services.media.image_access import MEDIA_IMAGE_URI_HEADER, link_is_signed, media_is_live
from app.backend.services.media.urls import get_signer

router = APIRouter(include_in_schema=False, tags=[SystemRoutes.tag()])


@router.get(
    SystemRoutes.MEDIA_IMAGE_ACCESS.value,
    status_code=204,
    responses={**empty_response(204, "The media is live: its public images may be served"),
               **problems(ErrorCode.MEDIA_NOT_FOUND)},
)
async def media_image_access(
    media_id: int,
    session: SessionDep,
    image_uri: Annotated[Optional[str], Header(alias=MEDIA_IMAGE_URI_HEADER)] = None,
) -> Response:
    """204 while the URL is signed by the API for this media and the media exists and is not archived, else 404
    media_not_found (nginx refuses the image); the signature first, so a forged URL costs no database read"""
    signed = image_uri is not None and link_is_signed(
        get_signer(), settings.storage.imgproxy.public_prefix, image_uri, media_id)
    if not signed or not await media_is_live(session, media_id):
        raise ApiError(ErrorCode.MEDIA_NOT_FOUND)
    return Response(status_code=204)
