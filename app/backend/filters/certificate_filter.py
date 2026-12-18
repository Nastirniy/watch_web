"""
CertificateFilterService - Filter service for the client certificates of users (GET /certificates/)
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import ClassVar, List, Optional, Union

from pydantic import BaseModel
from sqlmodel import col

from app.backend.auth.context import UserScope
from app.backend.auth.session.certificates import serial_forms
from app.backend.enums.general import CertificateSource, CertificateState
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.filters.user_filter import home_in
from app.backend.models.user import User
from app.backend.models.user_certificate import UserCertificate
from app.backend.services.certificates.user_certificates import state_clause
from app.backend.utils.columns import QueryT, not_archived


@dataclass(frozen=True, kw_only=True)
class CertificateCriteria(ListCriteria):
    """What CertificateFilterService filters by; each API version converts its query model into it"""
    state: Optional[CertificateState] = None
    source: Optional[CertificateSource] = None
    user_ids: Optional[List[int]] = None
    # The home node of the certificate's user: any of the posts; in any of the corps, in any of the brigades now (a
    # home post under the unit, or a home group that is the unit or lies below it). The route narrows them to the
    # caller's rights and turns them into home_scope; apply_filters applies post_ids again and refuses corps_ids /
    # brigade_ids without home_scope (it has no scope tree to resolve them).
    post_ids: Optional[List[int]] = None
    corps_ids: Optional[List[int]] = None
    brigade_ids: Optional[List[int]] = None
    expires_within_days: Optional[int] = None
    label_contains: Optional[str] = None
    serial: Optional[str] = None             # either form (serial_forms): nginx's 0A1B or the stored a1b
    revoked_from: Optional[datetime] = None
    revoked_to: Optional[datetime] = None


class CertificateFilterService(SimpleFilterEngine[CertificateCriteria]):
    """Certificates of non-archived users, in the scope of the caller (the home nodes of their users)"""

    MODEL = UserCertificate
    CRITERIA = CertificateCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "label", "not_after", "created_at"]

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[CertificateCriteria, BaseModel],
        home_scope: Optional[UserScope] = None,
    ) -> QueryT:
        """query selects UserCertificate. home_scope: the users whose certificates may be listed, by home node
        (filters/user_filter.home_in; None: every user, users without a home included): the caller's scope and the
        post_ids / corps_ids / brigade_ids filters, which the route resolves against the scope tree. post_ids narrow
        here too (defense in depth); corps_ids / brigade_ids without home_scope are a ValueError: ignoring them would
        list more than asked."""
        params = cls.criteria(params)
        if home_scope is None and (params.corps_ids or params.brigade_ids):
            raise ValueError("corps_ids / brigade_ids need home_scope: the route resolves them against the tree")

        query = query.join(User, col(User.id) == col(UserCertificate.user_id)).where(not_archived(User))
        covered = home_in(home_scope) if home_scope is not None else None
        if covered is not None:
            query = query.where(covered)
        query = cls._apply_in_list(query, col(User.post_id), params.post_ids)

        if params.state is not None:
            query = query.where(state_clause(CertificateState(params.state)))
        if params.source is not None:
            query = query.where(col(UserCertificate.source) == CertificateSource(params.source).value)
        query = cls._apply_in_list(query, col(UserCertificate.user_id), params.user_ids)
        query = cls._apply_contains(query, col(UserCertificate.label), params.label_contains)
        if params.serial:
            query = query.where(col(UserCertificate.serial).in_(sorted(serial_forms(params.serial))))
        query = cls._apply_range(query, col(UserCertificate.revoked_at), params.revoked_from, params.revoked_to)
        if params.expires_within_days is not None:
            # Not yet expired and expiring within the days (combine with state=active to leave out revoked ones)
            now = datetime.now(timezone.utc)
            query = cls._apply_range(query, col(UserCertificate.not_after), now,
                                     now + timedelta(days=params.expires_within_days))

        query = cls._apply_sorting(query, params)
        query = cls._apply_pagination(query, params)
        return query
