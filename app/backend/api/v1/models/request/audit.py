"""Request bodies of the audit log settings (PATCH /audit-logs/settings)."""
from typing import List, Optional

from pydantic import Field, field_validator

from app.backend.enums.audit import AuditCategory
from app.backend.enums.errors import FieldErrorCode
from app.backend.errors.coded import invalid
from app.backend.utils.validators import SecureBaseModel, not_null

# About a century: a larger number is a mistake, and "keep forever" is null
MAX_RETENTION_DAYS = 36500


class AuditCategorySettingsUpdate(SecureBaseModel):
    """What changes of one category; a member left out stays as it is"""
    category: AuditCategory
    enabled: Optional[bool] = Field(default=None, description="Write the events of the category. The category audit "
                                                              "cannot be switched off (422 "
                                                              "audit_category_not_switchable); the events the catalog "
                                                              "marks always_written are written whatever this says")
    retention_days: Optional[int] = Field(
        default=None, ge=1, le=MAX_RETENTION_DAYS,
        description="The daily retention run removes the rows of the category older than this many days, archived to "
                    "a file first; null: rows are kept. Not below min_purge_age_days (422 audit_purge_too_recent)")

    _not_null = not_null("enabled")


class AuditSettingsUpdate(SecureBaseModel):
    """The categories to change, each once"""
    categories: List[AuditCategorySettingsUpdate] = Field(min_length=1, max_length=len(AuditCategory))

    @field_validator("categories")
    @classmethod
    def each_category_once(cls, value: List[AuditCategorySettingsUpdate]) -> List[AuditCategorySettingsUpdate]:
        if len({item.category for item in value}) != len(value):
            raise invalid(FieldErrorCode.AUDIT_CATEGORIES_DUPLICATE)
        return value
