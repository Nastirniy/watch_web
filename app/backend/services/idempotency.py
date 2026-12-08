"""Idempotency keys of creates (table idempotency_keys, API.md "Creating an observation"). No FastAPI.

A client that sends `Idempotency-Key` with a create and loses the answer sends the same request again with the same
key and gets the first result instead of a second row. The route, inside the transaction of the create and after its
first lock:

1. stored_resource(): the key of this user and operation stored already with the same request answers its resource
   id (the route replays it); with another request it raises CodedError(IDEMPOTENCY_KEY_REUSED); unknown: None.
2. the ordinary create, then record() with the new resource id, in the same commit: a key and what it made are stored
   together or not at all.
3. Two requests with one key at once: the second record() waits for the first commit and then fails on the unique
   index (MariaDB 11.8 answers 1062, measured). is_key_conflict() recognises it; the route rolls back and runs the
   write again, whose stored_resource() now finds the row. Should the insert meet a write conflict (1020 / 1213)
   instead, it takes the route's one write-conflict retry like any other statement of the write.

Only hashes are stored: the key's (the collation utf8mb4_unicode_ci would make keys differing by case one) and the
request's, as the client sent it (model_dump(mode="json", exclude_unset=True): a default such as "now" would differ
on every retry). Rows are delivery data, removed after a day by the media worker (remove_expired)."""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Mapping, Optional

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.errors import ErrorCode
from app.backend.errors.coded import CodedError
from app.backend.models.idempotency_key import IdempotencyKey
from app.backend.utils.columns import table_of
from app.backend.utils.datetime_utils import get_default_timezone_datetime
from app.backend.utils.db_errors import is_unique_violation_of

#: The grammar of the header: 16 to 64 letters, digits, - and _ (a UUID fits)
KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,64}")
#: How long a key answers its first result (the media worker removes older rows)
KEY_LIFETIME = timedelta(hours=24)
INDEX = "uq_idempotency_keys_user_operation_key"
TABLE = table_of(IdempotencyKey)


def valid_key(key: str) -> bool:
    return KEY_PATTERN.fullmatch(key) is not None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def request_hash(payload: Mapping[str, object]) -> str:
    """sha256 hex of the canonical JSON of the request: sorted keys, no whitespace, UTF-8"""
    return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


@dataclass(frozen=True)
class IdempotentRequest:
    """One create sent with a key: who, which operation (the operationId), the key's and the request's hashes"""
    user_id: int
    operation: str
    key_hash: str
    request_hash: str

    @classmethod
    def of(cls, user_id: int, operation: str, key: str, payload: Mapping[str, object]) -> "IdempotentRequest":
        return cls(user_id=user_id, operation=operation, key_hash=_sha256(key), request_hash=request_hash(payload))


async def stored_resource(session: AsyncSession, request: IdempotentRequest) -> Optional[int]:
    """The resource id the key made for the same request; None when the key is not stored. The key stored with another
    request: CodedError(IDEMPOTENCY_KEY_REUSED)"""
    row = (await session.exec(select(IdempotencyKey).where(
        col(IdempotencyKey.user_id) == request.user_id,
        col(IdempotencyKey.operation) == request.operation,
        col(IdempotencyKey.key_hash) == request.key_hash,
    ))).first()
    if row is None:
        return None
    if row.request_hash != request.request_hash:
        raise CodedError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
    return row.resource_id


async def record(session: AsyncSession, request: IdempotentRequest, resource_id: int) -> None:
    """Store the key with what it made, in the caller's transaction (flushed: a second request with the key fails here,
    is_key_conflict)"""
    session.add(IdempotencyKey(user_id=request.user_id, operation=request.operation, key_hash=request.key_hash,
                               request_hash=request.request_hash, resource_id=resource_id))
    await session.flush()


def is_key_conflict(exc: IntegrityError) -> bool:
    """The unique index of the keys refused a row: another request with the key committed first"""
    return is_unique_violation_of(exc, IdempotencyKey.__tablename__, INDEX)


async def remove_expired(session_maker: async_sessionmaker[AsyncSession], older_than: timedelta = KEY_LIFETIME,
                         batch: int = 500) -> int:
    """Remove the keys older than older_than; the number removed. Batches by the primary key, oldest first: the ids of a
    batch are read, the read ends, then a DELETE of exactly those ids is the first statement of its own transaction (a
    DELETE after a plain read answers 1020 under snapshot isolation while writers insert; services/events/cleanup.py).
    Two media workers are safe: a batch the other removed first deletes nothing."""
    removed = 0
    async with session_maker() as session:
        while True:
            cutoff = get_default_timezone_datetime() - older_than
            ids = list((await session.exec(select(IdempotencyKey.id).where(col(IdempotencyKey.created_at) < cutoff)
                                           .order_by(col(IdempotencyKey.id)).limit(batch))).all())
            await session.commit()
            if not ids:
                return removed
            result = await session.exec(delete(TABLE).where(TABLE.c.id.in_(ids)))
            await session.commit()
            removed += result.rowcount or 0
            if len(ids) < batch:
                return removed
