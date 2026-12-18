"""Idempotency-Key on POST /observations/create (services/idempotency.py, API.md "Creating an observation").

A key is stored in the transaction of the create with the observation it made; the same key and request again
answers that observation (Idempotency-Replayed: true) without a second row, audit row or event; the same key with
another request is 422 idempotency_key_reused. Keys belong to one user and one operation."""
import asyncio
import json
from datetime import timedelta
from typing import Optional

import pytest
from sqlalchemy import delete, func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.config import settings
from app.backend.enums.errors import ErrorCode
from app.backend.enums.events import EventType
from app.backend.enums.general import Permissions, UserType
from app.backend.enums.routes import ObservationRoutes
from app.backend.errors.coded import CodedError
from app.backend.models.audit import AuditLog
from app.backend.models.idempotency_key import IdempotencyKey
from app.backend.models.observation import Observation
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.post import Post
from app.backend.models.role import Permission, RolePermission
from app.backend.models.role_assignment import RoleAssignment
from app.backend.services import idempotency
from app.backend.utils.datetime_utils import get_default_timezone_datetime
from tests.helpers import give, make_dictionary, make_group, make_post, make_user, observation_payload

OPERATION = "create_observation"
KEY = "3f2b8c1e-5d4a-4f6b-9a7c-2e1d0b9c8a7f"
CREATE = V1.path(ObservationRoutes.CREATE)
OPERATOR = [Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_CREATE]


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


# ----------------------------------------------------------------- the route

@pytest.fixture
def events_on(monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)


async def _setup(db):
    post = await make_post(db)
    ids = await make_dictionary(db)
    user = await make_user(db, perms=OPERATOR, post_id=post.id)
    return post, ids["signal_type_id"], user


async def _counts(session_maker, observation_id: int) -> tuple:
    """Observations, observation.create audit rows and observation.changed events of the observation, key rows"""
    async with session_maker() as fresh:
        observations = (await fresh.exec(select(func.count()).select_from(Observation))).one()
        audits = (await fresh.exec(select(func.count()).select_from(AuditLog).where(
            col(AuditLog.resource_type) == "observation", col(AuditLog.resource_id) == observation_id))).one()
        events = [row for row in (await fresh.exec(select(OutboxEvent).where(
            col(OutboxEvent.type) == EventType.OBSERVATION_CHANGED.value))).all()
            if json.loads(row.payload)["observation_id"] == observation_id]
        keys = (await fresh.exec(select(IdempotencyKey.resource_id))).all()
    return observations, audits, len(events), list(keys)


def _with_key(auth: dict, key: str = KEY) -> dict:
    return {**auth, "Idempotency-Key": key}


@pytest.mark.asyncio
async def test_without_the_header_nothing_changes(client, db, headers, session_maker):
    post, signal_type_id, user = await _setup(db)
    response = await client.post(CREATE, json=observation_payload(post.id, signal_type_id), headers=headers(user))
    assert response.status_code == 200, response.text
    assert "idempotency-replayed" not in response.headers
    assert (await _counts(session_maker, response.json()["id"]))[3] == []


@pytest.mark.asyncio
async def test_a_repeat_answers_the_first_observation(client, db, headers, session_maker, events_on):
    post, signal_type_id, user = await _setup(db)
    body = observation_payload(post.id, signal_type_id)
    auth = _with_key(headers(user))
    first = await client.post(CREATE, json=body, headers=auth)
    assert first.status_code == 200, first.text
    assert "idempotency-replayed" not in first.headers
    observation_id = first.json()["id"]
    assert await _counts(session_maker, observation_id) == (1, 1, 1, [observation_id])

    again = await client.post(CREATE, json=body, headers=auth)
    assert again.status_code == 200, again.text
    assert again.headers["idempotency-replayed"] == "true"
    assert again.json() == first.json()
    assert await _counts(session_maker, observation_id) == (1, 1, 1, [observation_id]), "no second row, audit or event"


@pytest.mark.asyncio
async def test_a_retry_without_observed_at_replays_the_first_time(client, db, headers):
    """observed_at defaults to now: the hash is of what the client sent, not of the validated model"""
    post, signal_type_id, user = await _setup(db)
    body = observation_payload(post.id, signal_type_id)
    del body["observed_at"]
    first = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    await asyncio.sleep(0.01)
    again = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert again.headers["idempotency-replayed"] == "true"
    assert again.json()["observed_at"] == first.json()["observed_at"]


@pytest.mark.asyncio
async def test_the_key_with_another_request_is_refused(client, db, headers, session_maker):
    post, signal_type_id, user = await _setup(db)
    body = observation_payload(post.id, signal_type_id)
    assert (await client.post(CREATE, json=body, headers=_with_key(headers(user)))).status_code == 200
    other = await client.post(CREATE, json={**body, "comment": "another"}, headers=_with_key(headers(user)))
    assert other.status_code == 422, other.text
    assert other.json()["code"] == "idempotency_key_reused"
    assert (await _counts(session_maker, 0))[0] == 1


@pytest.mark.parametrize("key", ["short", "a" * 65, "with space in the key!!"])
@pytest.mark.asyncio
async def test_a_malformed_key_is_a_header_field_error(client, db, headers, session_maker, key):
    post, signal_type_id, user = await _setup(db)
    response = await client.post(CREATE, json=observation_payload(post.id, signal_type_id),
                                 headers=_with_key(headers(user), key))
    assert response.status_code == 422, response.text
    (item,) = response.json()["errors"]
    assert item == {"code": "idempotency_key_invalid", "detail": item["detail"], "parameter": "Idempotency-Key",
                    "location": "header"}
    assert (await _counts(session_maker, 0))[0] == 0


@pytest.mark.asyncio
async def test_keys_of_two_users_are_independent(client, db, headers):
    post, signal_type_id, user = await _setup(db)
    colleague = await make_user(db, perms=OPERATOR, post_id=post.id)
    body = observation_payload(post.id, signal_type_id)
    mine = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    theirs = await client.post(CREATE, json=body, headers=_with_key(headers(colleague)))
    assert mine.status_code == theirs.status_code == 200
    assert mine.json()["id"] != theirs.json()["id"]
    assert "idempotency-replayed" not in theirs.headers
    assert theirs.json()["user"]["id"] == colleague.id


@pytest.mark.asyncio
async def test_a_repeat_after_losing_the_permission_is_refused(client, db, headers):
    """The access checks run before the key is looked at: a lost observation.create answers 403, not the result"""
    post, signal_type_id, user = await _setup(db)
    body = observation_payload(post.id, signal_type_id)
    assert (await client.post(CREATE, json=body, headers=_with_key(headers(user)))).status_code == 200
    role_id = (await db.exec(select(RoleAssignment.role_id).where(col(RoleAssignment.user_id) == user.id))).one()
    permission_id = (await db.exec(select(Permission.id).where(
        col(Permission.name) == Permissions.OBSERVATION_CREATE.value))).one()
    await db.exec(delete(RolePermission).where(col(RolePermission.role_id) == role_id,
                                               col(RolePermission.permission_id) == permission_id))
    await db.commit()
    again = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert again.status_code == 403, again.text


@pytest.mark.asyncio
async def test_a_repeat_after_the_post_was_archived_still_replays(client, db, headers):
    """The key is read before the state checks: the stored create is answered, not 409 post_archived (the rights come
    from the group above the post: a grant on an archived post itself no longer applies)"""
    group = await make_group(db)
    post = await make_post(db, group_id=group.id)
    signal_type_id = (await make_dictionary(db))["signal_type_id"]
    user = await make_user(db, user_type=UserType.OPERATOR)
    await give(db, user, OPERATOR, Node.group(group.id))
    body = observation_payload(post.id, signal_type_id)
    first = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert first.status_code == 200, first.text
    row = (await db.exec(select(Post).where(col(Post.id) == post.id))).one()
    row.is_deleted = True
    db.add(row)
    await db.commit()
    again = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert again.status_code == 200, again.text
    assert again.headers["idempotency-replayed"] == "true" and again.json()["id"] == first.json()["id"]
    fresh = await client.post(CREATE, json=body, headers=_with_key(headers(user), "b" * 32))
    assert fresh.status_code == 409 and fresh.json()["code"] == "post_archived", fresh.text


@pytest.mark.asyncio
async def test_a_repeat_after_the_post_was_archived_is_refused_to_a_grant_at_the_post(client, db, headers):
    """The usual operator: rights granted at the post itself stop applying when it is archived, so the repeat answers
    403 like any create there (API.md); a new key does too, so no duplicate can follow"""
    post, signal_type_id, user = await _setup(db)
    body = observation_payload(post.id, signal_type_id)
    assert (await client.post(CREATE, json=body, headers=_with_key(headers(user)))).status_code == 200
    row = (await db.exec(select(Post).where(col(Post.id) == post.id))).one()
    row.is_deleted = True
    db.add(row)
    await db.commit()
    again = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert again.status_code == 403, again.text
    fresh = await client.post(CREATE, json=body, headers=_with_key(headers(user), "b" * 32))
    assert fresh.status_code == 403, fresh.text


@pytest.mark.asyncio
async def test_a_repeat_after_the_observation_was_archived_replays_it_archived(client, db, headers, session_maker,
                                                                             events_on):
    """Owner decision 2026-12-09 (variant A): the web clears the form only on a 200, so a repeat of a create archived
    since must answer it (is_deleted true), never 404: a 404 keeps the form, the user sends it again and the archived
    observation comes back as a new one"""
    post, signal_type_id, user = await _setup(db)
    archiver = await make_user(db, perms=[Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_ARCHIVE,
                                          Permissions.OBSERVATION_MANAGE_ANY],
                               post_id=post.id, user_type=UserType.ADMINISTRATOR)
    body = observation_payload(post.id, signal_type_id)
    first = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert first.status_code == 200, first.text
    observation_id = first.json()["id"]
    archived = await client.post(V1.path(ObservationRoutes.OBSERVATION_ARCHIVE, observation_id=observation_id),
                                 headers=headers(archiver))
    assert archived.status_code == 200, archived.text
    before = await _counts(session_maker, observation_id)
    assert before == (1, 2, 2, [observation_id]), "create and archive: two audit rows, two events"

    again = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert again.status_code == 200, again.text
    assert again.headers["idempotency-replayed"] == "true"
    assert again.json()["id"] == observation_id and again.json()["is_deleted"] is True
    assert await _counts(session_maker, observation_id) == before, "the repeat wrote nothing"


@pytest.mark.asyncio
async def test_a_write_conflict_retry_stores_one_key(client, db, headers, session_maker, monkeypatch, events_on):
    from app.backend.api.v1 import observations as observations_module
    post, signal_type_id, user = await _setup(db)
    real = observations_module.create_audit_log
    attempts = []

    async def audit(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError("INSERT INTO audit_logs ...", {}, Exception(1020, "Record has changed since last read"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(observations_module, "create_audit_log", audit)
    response = await client.post(CREATE, json=observation_payload(post.id, signal_type_id),
                                 headers=_with_key(headers(user)))
    assert response.status_code == 200, response.text
    assert len(attempts) == 2
    observation_id = response.json()["id"]
    assert await _counts(session_maker, observation_id) == (1, 1, 1, [observation_id]), "one audit row, one event"


@pytest.mark.asyncio
async def test_a_key_stored_meanwhile_replays_after_the_unique_index_refuses(client, db, headers, session_maker,
                                                                            monkeypatch, events_on):
    """The other request committed the key between this request's read and its insert: the unique index refuses the
    insert, the write runs again and replays (a rerun that does not spend the write-conflict retry)"""
    post, signal_type_id, user = await _setup(db)
    body = observation_payload(post.id, signal_type_id)
    first = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    real = idempotency.stored_resource
    reads = []

    async def blind_once(*args, **kwargs):
        reads.append(1)
        return None if len(reads) == 1 else await real(*args, **kwargs)

    monkeypatch.setattr(idempotency, "stored_resource", blind_once)
    again = await client.post(CREATE, json=body, headers=_with_key(headers(user)))
    assert again.status_code == 200, again.text
    assert len(reads) == 2
    assert again.headers["idempotency-replayed"] == "true" and again.json()["id"] == first.json()["id"]
    assert await _counts(session_maker, first.json()["id"]) == (1, 1, 1, [first.json()["id"]]), "the rerun wrote nothing"


@pytest.mark.separate_connections
@pytest.mark.asyncio
async def test_two_requests_with_one_key_at_once(client, db, headers, session_maker):
    """The answers of a double click. SQLite serialises the two writes (BEGIN IMMEDIATE), so the second one finds the
    key and replays; the unique-index path of a true overlap is the blind_once test above and the MariaDB race of
    Task B4 (commit 000a5bf), not this test"""
    post, signal_type_id, user = await _setup(db)
    body = observation_payload(post.id, signal_type_id)
    auth = _with_key(headers(user))
    answers = await asyncio.gather(*(client.post(CREATE, json=body, headers=auth) for _ in range(2)))
    await db.commit()
    assert [answer.status_code for answer in answers] == [200, 200], [answer.text for answer in answers]
    assert answers[0].json()["id"] == answers[1].json()["id"]
    assert sorted(answer.headers.get("idempotency-replayed", "") for answer in answers) == ["", "true"]
    assert (await _counts(session_maker, answers[0].json()["id"]))[:2] == (1, 1)
