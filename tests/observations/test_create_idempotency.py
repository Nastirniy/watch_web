"""Idempotency-Key on POST /observations/create (services/idempotency.py, API.md "Creating an observation").

A key is stored in the transaction of the create with the observation it made; the same key and request again
answers that observation (Idempotency-Replayed: true) without a second row, audit row or event; the same key with
another request is 422 idempotency_key_reused. Keys belong to one user and one operation."""
from datetime import timedelta
from typing import Optional

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select

from app.backend.enums.errors import ErrorCode
from app.backend.errors.coded import CodedError
from app.backend.models.idempotency_key import IdempotencyKey
from app.backend.services import idempotency
from app.backend.utils.datetime_utils import get_default_timezone_datetime

OPERATION = "create_observation"
KEY = "3f2b8c1e-5d4a-4f6b-9a7c-2e1d0b9c8a7f"


def _request(user_id: int = 1, key: str = KEY, payload: Optional[dict] = None) -> idempotency.IdempotentRequest:
    return idempotency.IdempotentRequest.of(user_id, OPERATION, key, payload if payload is not None else {"a": 1})


# ----------------------------------------------------------------- the service

def test_request_hash_is_canonical():
    assert idempotency.request_hash({"b": [1, 2], "a": "x"}) == idempotency.request_hash({"a": "x", "b": [1, 2]})
    assert idempotency.request_hash({"a": 1}) != idempotency.request_hash({"a": 2})
    assert len(idempotency.request_hash({})) == 64


@pytest.mark.parametrize("key, valid", [
    ("a" * 16, True), ("A-b_9" * 12 + "abcd", True), ("a" * 15, False), ("a" * 65, False),
    ("a" * 15 + " ", False), ("a" * 15 + ".", False), ("", False),
])
def test_key_grammar(key, valid):
    assert idempotency.valid_key(key) is valid


def test_keys_differing_by_case_are_two_keys():
    """MariaDB compares the column under utf8mb4_unicode_ci: the stored hash keeps upper and lower case apart"""
    assert _request(key="a" * 16).key_hash != _request(key="A" * 16).key_hash


@pytest.mark.asyncio
async def test_record_then_replay(db):
    request = _request()
    assert await idempotency.stored_resource(db, request) is None
    await idempotency.record(db, request, resource_id=41)
    await db.commit()
    assert await idempotency.stored_resource(db, request) == 41
    rows = (await db.exec(select(IdempotencyKey))).all()
    assert [(row.user_id, row.operation, row.resource_id) for row in rows] == [(1, OPERATION, 41)]
    assert KEY not in {rows[0].key_hash, rows[0].request_hash}, "only hashes are stored"


@pytest.mark.asyncio
async def test_another_request_with_the_key_is_refused(db):
    await idempotency.record(db, _request(), resource_id=41)
    await db.commit()
    with pytest.raises(CodedError) as caught:
        await idempotency.stored_resource(db, _request(payload={"a": 2}))
    assert caught.value.code is ErrorCode.IDEMPOTENCY_KEY_REUSED


@pytest.mark.asyncio
async def test_keys_belong_to_one_user(db):
    await idempotency.record(db, _request(user_id=1), resource_id=41)
    await db.commit()
    assert await idempotency.stored_resource(db, _request(user_id=2)) is None
    await idempotency.record(db, _request(user_id=2), resource_id=42)
    await db.commit()
    assert await idempotency.stored_resource(db, _request(user_id=2)) == 42


@pytest.mark.asyncio
async def test_a_second_record_of_one_key_is_a_key_conflict(db):
    await idempotency.record(db, _request(), resource_id=41)
    await db.commit()
    with pytest.raises(IntegrityError) as caught:
        await idempotency.record(db, _request(), resource_id=42)
    assert idempotency.is_key_conflict(caught.value)
    await db.rollback()


@pytest.mark.asyncio
async def test_remove_expired_deletes_only_old_rows(db, session_maker):
    now = get_default_timezone_datetime()
    for user_id, age in ((1, timedelta(hours=25)), (2, timedelta(hours=30)), (3, timedelta(hours=1))):
        await idempotency.record(db, _request(user_id=user_id), resource_id=user_id)
        row = (await db.exec(select(IdempotencyKey).where(col(IdempotencyKey.user_id) == user_id))).one()
        row.created_at = now - age
        db.add(row)
    await db.commit()
    assert await idempotency.remove_expired(session_maker, timedelta(hours=24), batch=1) == 2
    await db.commit()
    assert (await db.exec(select(IdempotencyKey.user_id))).all() == [3]
