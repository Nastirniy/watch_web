"""The switch and the retention of every audit category: one row per category (services/audit/settings.py)."""
from datetime import datetime
from typing import Optional

from sqlmodel import Field, SQLModel


class AuditSetting(SQLModel, table=True):
    """The settings of one audit category (enums/audit.py AuditCategory), changed through PATCH /audit-logs/settings.

    enabled: the category is written (a category that is off writes no row, except the events of ALWAYS_WRITTEN; the
    category audit is never off). retention_days: the daily retention run removes the rows of the category older than
    this, archived to a file first (never below audit.min_purge_age_days; null: rows are kept). updated_by: who changed
    the row last; no foreign key (an actor column, migration 028). A category without a row is on and keeps its
    rows. Seeding inserts the missing rows; a restore keeps the rows of the replaced database."""
    __tablename__ = "audit_settings"

    category: str = Field(primary_key=True, max_length=24)
    enabled: bool = Field(default=True)
    retention_days: Optional[int] = Field(default=None)
    updated_at: Optional[datetime] = Field(default=None)
    updated_by: Optional[int] = Field(default=None)
