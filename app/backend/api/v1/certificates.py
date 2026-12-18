from typing import Annotated, List

from cryptography.hazmat.primitives import serialization
from fastapi import APIRouter, Depends, Query
from sqlmodel import select

from app.backend.api.shared.dependencies import SessionDep
from app.backend.api.v1.models.query.certificates import CertificateFilterParams
from app.backend.api.v1.models.response.certificates import (
    CertificateAuthorityResponse,
    CertificateResponse,
    CrlInfo,
    certificate_to_response,
)
from app.backend.auth.access_control import AccessControlService
from app.backend.auth.context import AuthContext, UserScope
from app.backend.auth.require import require
from app.backend.config import settings
from app.backend.enums.errors import AccessErrorCode, ErrorCode
from app.backend.enums.general import Permissions
from app.backend.enums.routes import CertificateRoutes
from app.backend.errors.openapi import GUARDED, WORKSPACE_PROBLEMS, problems
from app.backend.errors.problems import ApiError
from app.backend.filters.certificate_filter import CertificateFilterService
from app.backend.models.user_certificate import UserCertificate
from app.backend.pki.authority import load_ca_certificate, sha256_fingerprint
from app.backend.services.certificates.crl import crl_status
from app.backend.services.scope.units import membership_nodes

router = APIRouter(prefix=CertificateRoutes.BASE.value, tags=[CertificateRoutes.tag()])

# The rights the list reads its rows by (the users both cover, by home node); its scope filters follow them
_LIST_RIGHTS = (Permissions.CERTIFICATE_VIEW, Permissions.USER_VIEW)


@router.get(
    CertificateRoutes.ROOT.value,
    responses=problems(AccessErrorCode.FILTER_OUTSIDE_SCOPE, *GUARDED),
)
async def list_certificates(
        filters: Annotated[CertificateFilterParams, Query()],
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require(all=[Permissions.CERTIFICATE_VIEW]))],
) -> List[CertificateResponse]:
    """The certificates of non-archived users both certificate.view and user.view cover by their home node: a home
    post where both are in effect, a home group (a corps, a brigade, a plain group) with both held at the group or
    above it, users without a home with both at the root; revoked and expired ones included. post_ids, corps_ids and
    brigade_ids narrow the list by the home node now (the home post there; for a unit also a home group that is the
    unit or lies below it); ids outside these rights are dropped, and a field with none inside answers 403
    filter_outside_scope."""
    filters = AccessControlService.narrow_scope_filters(auth, filters, posts=_LIST_RIGHTS, records=_LIST_RIGHTS)
    scope = auth.user_scope(Permissions.CERTIFICATE_VIEW).narrowed(auth.user_scope(Permissions.USER_VIEW))
    asked = membership_nodes(auth.tree, filters)
    if asked is not None:
        scope = scope.narrowed(UserScope(posts=asked.posts, groups=asked.groups))
    query = CertificateFilterService.apply_filters(select(UserCertificate), filters, home_scope=scope)
    return [certificate_to_response(row) for row in (await session.exec(query)).all()]


@router.get(
    CertificateRoutes.AUTHORITY.value,
    responses=problems(ErrorCode.CERTIFICATE_AUTHORITY_NOT_CONFIGURED, *WORKSPACE_PROBLEMS),
)
async def get_certificate_authority(
        session: SessionDep,
        auth: Annotated[AuthContext, Depends(require())],
) -> CertificateAuthorityResponse:
    """The client certificate authority: its certificate and the state of the published CRL. 503 when the server
    has no PKI configured."""
    if not settings.pki.is_configured():
        raise ApiError(ErrorCode.CERTIFICATE_AUTHORITY_NOT_CONFIGURED)
    ca_cert = load_ca_certificate(settings.pki.ca_cert_path)
    status = await crl_status(session)
    return CertificateAuthorityResponse(
        subject=ca_cert.subject.rfc4514_string(),
        not_after=ca_cert.not_valid_after_utc,
        fingerprint_sha256=sha256_fingerprint(ca_cert),
        certificate_pem=ca_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        crl=CrlInfo(this_update=status.this_update, next_update=status.next_update,
                    revoked_count=status.revoked_count),
    )
