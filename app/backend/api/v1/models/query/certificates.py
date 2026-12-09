"""
CertificateFilterParams - Strongly typed filter parameters of GET /certificates/
"""

from typing import List, Literal, Optional

from pydantic import Field, field_validator

from app.backend.api.v1.models.query.base import BaseFilterParams
from app.backend.enums.errors import FieldErrorCode
from app.backend.enums.general import CertificateSource, CertificateState
from app.backend.errors.coded import invalid
from app.backend.pki.profile import LABEL_MAX_LENGTH, normalize_label
from app.backend.utils.validators import UtcDatetime

# A serial as nginx writes it (0A1B, 0A:1B) or as it is stored (a1b): hex digits, optionally grouped by ':' or '-'
SERIAL_FORM = r"^[0-9A-Fa-f]+([:-][0-9A-Fa-f]+)*$"
_OUTSIDE = ("Ids outside your rights (unknown ones alike) are dropped; none inside answers 403 filter_outside_scope")
_UNIT_RIGHTS = ("A group is within your rights when it lies inside a subtree where you hold scope_group.view, or on "
                "one path with a node where you hold certificate.view and with one where you hold user.view. ")

# Fields the results can be sorted by; sort_by accepts exactly these (another value answers 422)
CertificateSortField = Literal["id", "label", "not_after", "created_at"]


class CertificateFilterParams(BaseFilterParams):
    """Filter parameters of the certificates across users"""

    sort_by: Optional[CertificateSortField] = Field(default=None, description="Field to sort by")

    state: Optional[CertificateState] = Field(
        default=None, description="active, expired (not_after in the past) or revoked; computed when read")
    source: Optional[CertificateSource] = Field(
        default=None, description="issued (by this server), uploaded (a file), legacy (from before the upgrade) or "
                                  "configured (the development seed)")
    user_ids: Optional[List[int]] = Field(
        default=None, description="The certificates of any of these users: ?user_ids=1&user_ids=2 (a user outside "
                                  "the list gives nothing)")
    post_ids: Optional[List[int]] = Field(
        default=None, description="The certificates of the users whose home post is any of these: "
                                  "?post_ids=1&post_ids=2. A post where certificate.view and user.view are not both "
                                  "in effect is outside your rights. " + _OUTSIDE)
    corps_ids: Optional[List[int]] = Field(
        default=None, description="The certificates of the users whose home node is in any of these corps now (a home "
                                  "post in it, its brigades included, or the corps or a group below it as the home "
                                  "group); an id of another kind gives nothing. " + _UNIT_RIGHTS + _OUTSIDE)
    brigade_ids: Optional[List[int]] = Field(
        default=None, description="The certificates of the users whose home node is in any of these brigades now (a "
                                  "home post in it, or the brigade or a group below it as the home group); an id of "
                                  "another kind gives nothing. " + _UNIT_RIGHTS + _OUTSIDE)
    label_contains: Optional[str] = Field(
        default=None, max_length=LABEL_MAX_LENGTH, description="Label contains text, any case (trimmed; the label grammar: no "
                                                 "control characters, certificate_label_invalid otherwise)")
    serial: Optional[str] = Field(
        default=None, max_length=64, pattern=SERIAL_FORM,
        description="Serial number in hex, either form: as nginx writes it (0A1B, ':' or '-' between the bytes "
                    "allowed) or as stored (a1b); any case, leading zeros ignored. Legacy and configured rows hold no "
                    "serial and never match")
    revoked_from: Optional[UtcDatetime] = Field(default=None, description="Revoked at or after (revoked_at)")
    revoked_to: Optional[UtcDatetime] = Field(default=None, description="Revoked at or before (revoked_at)")
    expires_within_days: Optional[int] = Field(
        default=None, ge=0, le=3650,
        description="Not yet expired and expiring within this many days (with state=active: revoked ones left out)")

    @field_validator("label_contains")
    @classmethod
    def label_text(cls, value: Optional[str]) -> Optional[str]:
        """The grammar of a certificate label (pki/profile.normalize_label): trimmed, no control or format character"""
        if value is None:
            return value
        label = normalize_label(value)
        if label is None:
            raise invalid(FieldErrorCode.CERTIFICATE_LABEL_INVALID)
        return label
