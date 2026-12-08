"""One row per create made with an Idempotency-Key: delivery data, never a record (deleted after a day)."""
from datetime import datetime

from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from app.backend.utils.datetime_utils import get_default_timezone_datetime


class IdempotencyKey(SQLModel, table=True):
    """The key a client sent with a create, stored in the transaction of the create with the id of what it made
    (services/idempotency.py): the same key with the same request again answers that resource, with another request
    422 idempotency_key_reused.

    key_hash is the sha256 of the key: the database collation (utf8mb4_unicode_ci) would make two keys that differ only
    by case one. operation is the operationId of the route (the table serves any create). No foreign key (migration
    028). Removed by the media worker after a day (services/idempotency.remove_expired)."""
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        Index("uq_idempotency_keys_user_operation_key", "user_id", "operation", "key_hash", unique=True),
    )

    id: int = Field(default=None, primary_key=True)   # the type of a stored row: None only until the insert's flush
    user_id: int
    operation: str = Field(max_length=48)
    key_hash: str = Field(max_length=64)               # sha256 hex of the Idempotency-Key
    request_hash: str = Field(max_length=64)           # sha256 hex of the request as the client sent it
    resource_id: int                                   # what the first request created
    created_at: datetime = Field(default_factory=get_default_timezone_datetime)
