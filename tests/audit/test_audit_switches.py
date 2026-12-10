"""A switched-off audit category writes nothing (part 6, task 8), and nothing else changes: the request answers as
before, its changes are committed, its events are published. The category audit and the events of ALWAYS_WRITTEN are
written whatever the switches say."""
import json
from typing import Any, Dict, get_args, get_origin

import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.service import AuthService
from app.backend.config import settings
from app.backend.enums.audit import ALWAYS_WRITTEN, SWITCHABLE, AuditCategory, AuditEvent
from app.backend.enums.events import AUDIT_EVENT_TYPES, EventType
from app.backend.enums.general import Permissions
from app.backend.enums.routes import (
    AuditRoutes,
    AuthRoutes,
    MediaRoutes,
    ObservationRoutes,
    RoleRoutes,
    SearchRoutes,
    TagRoutes,
    UserRoutes,
)
from app.backend.errors.coded import is_optional
from app.backend.models.audit import AuditLog
from app.backend.models.audit_settings import AuditSetting
from app.backend.models.observation import Observation, Tag
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.role import Permission
from app.backend.services.audit import create_audit_log
from app.backend.services.audit.settings import invalidate_audit_settings_cache
from tests.helpers import (
    make_admin,
    make_certificate,
    make_certificate_row,
    make_dictionary,
    make_media,
    make_observation,
    make_post,
    make_role,
    make_user,
    nginx_headers,
    observation_payload,
)

SETTINGS = V1.path(AuditRoutes.SETTINGS)
LOGIN = V1.path(AuthRoutes.LOGIN)
ME = V1.path(AuthRoutes.ME)
OFF = sorted(category.value for category in SWITCHABLE)


async def _switch_off(client, h, *categories: str) -> None:
    """Through the API: the process that changed the settings goes by them at once"""
    response = await client.patch(
        SETTINGS, json={"categories": [{"category": name, "enabled": False} for name in categories]}, headers=h)
    assert response.status_code == 200, response.text


async def _everything_off(db) -> None:
    """Straight into the table (no audit.settings_update row in the way of the counts)"""
    for name in OFF:
        db.add(AuditSetting(category=name, enabled=False))
    await db.commit()
    invalidate_audit_settings_cache()


async def _codes(session_maker) -> list:
    async with session_maker() as fresh:
        return list((await fresh.exec(select(AuditLog.event).order_by(col(AuditLog.id)))).all())


async def _published(session_maker) -> list:
    async with session_maker() as fresh:
        return list((await fresh.exec(select(OutboxEvent.type).order_by(col(OutboxEvent.id)))).all())


def _sample(annotation: Any) -> Any:
    if get_origin(annotation) is list:
        return [_sample(get_args(annotation)[0])]
    return {str: "value", int: 1, bool: True}[annotation]


def _params(event: AuditEvent) -> Dict[str, Any]:
    """The required params of the event, each with a value of its type"""
    return {name: _sample(annotation) for name, annotation in event.params.items() if not is_optional(annotation)}


# ---------------------------------------------------------------- the writer

async def test_a_category_that_is_off_writes_no_row(db):
    await _everything_off(db)
    row = await create_audit_log(db, AuditEvent.TAG_CREATE, params={"tag_name": "Red"})
    assert row is None and not db.new
    await db.commit()
    assert (await db.exec(select(AuditLog))).all() == []


async def test_wrong_params_are_refused_even_when_the_category_is_off(db):
    """A writer with a mistake in its params fails in every deployment, whatever its switches"""
    await _everything_off(db)
    with pytest.raises(TypeError):
        await create_audit_log(db, AuditEvent.TAG_CREATE, params={"nothing": 1})


@pytest.mark.raw_audit_rows      # rows written by hand, no write path (tests/conftest.py events_follow_audit)
@pytest.mark.parametrize("event", sorted(ALWAYS_WRITTEN, key=lambda member: member.code), ids=lambda e: e.code)
async def test_always_written_events_ignore_every_switch(db, event):
    await _everything_off(db)
    row = await create_audit_log(db, event, params=_params(event))
    assert row is not None and row.event == event.code
    await db.commit()


@pytest.mark.parametrize("event", sorted((e for e in AuditEvent if e.category is AuditCategory.AUDIT),
                                         key=lambda member: member.code), ids=lambda e: e.code)
async def test_audit_events_are_written_with_every_category_off(db, event):
    await _everything_off(db)
    # a stored switch of the category audit (a row written by hand) is not obeyed either
    db.add(AuditSetting(category="audit", enabled=False))
    await db.commit()
    invalidate_audit_settings_cache()
    assert await create_audit_log(db, event, params=_params(event)) is not None
    await db.commit()


async def test_a_switchable_event_of_an_always_written_category_follows_the_switch(db):
    """Whole events, never the category: with access off the grants are written, a user archive is not"""
    await _everything_off(db)
    assert await create_audit_log(db, AuditEvent.USER_ARCHIVE, params={"username": "someone"}) is None
    assert await create_audit_log(db, AuditEvent.USER_CERTIFICATE_EXPORT, params=_params(
        AuditEvent.USER_CERTIFICATE_EXPORT)) is None
    assert await create_audit_log(db, AuditEvent.OBSERVATION_REPORT_EXPORT, params=_params(
        AuditEvent.OBSERVATION_REPORT_EXPORT)) is None
    await db.rollback()


# ---------------------------------------------------------------- requests

async def test_reads_off_search_writes_nothing_and_answers_200(client, db, headers, session_maker):
    admin = await make_admin(db)
    h = headers(admin)
    await _switch_off(client, h, "reads")
    response = await client.get(V1.path(SearchRoutes.TAGS), headers=h)
    assert response.status_code == 200, response.text
    assert await _codes(session_maker) == ["audit.settings_update"]
    # on again: the next search is written
    back = await client.patch(SETTINGS, json={"categories": [{"category": "reads", "enabled": True}]}, headers=h)
    assert back.status_code == 200
    assert (await client.get(V1.path(SearchRoutes.TAGS), headers=h)).status_code == 200
    assert await _codes(session_maker) == ["audit.settings_update", "audit.settings_update", "search.tags"]


async def test_data_off_observation_create_still_commits_the_observation(client, db, headers, session_maker):
    post = await make_post(db)
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    await _switch_off(client, h, "data")
    created = await client.post(V1.path(ObservationRoutes.CREATE), json=observation_payload(post.id, ids["signal_type_id"]),
                                headers=h)
    assert created.status_code == 200, created.text
    async with session_maker() as fresh:
        assert (await fresh.exec(select(Observation.id))).all() == [created.json()["id"]]
    assert "observation.create" not in await _codes(session_maker)


async def test_certificate_login_with_authentication_off_writes_no_row_and_logs_in(client, db, headers, production,
                                                                                    session_maker):
    post = await make_post(db)
    user = await make_user(db, post_id=post.id)
    cert = make_certificate("cn-switch-login", 0x7C01)
    await make_certificate_row(db, user, cert=cert)
    await _switch_off(client, headers(await make_admin(db)), "authentication")

    ok = await client.post(LOGIN, headers=nginx_headers(cert))
    assert ok.status_code == 200, ok.text
    me = await client.get(ME, headers={**nginx_headers(cert), "Authorization": f"Bearer {ok.json()['access_token']}"})
    assert me.status_code == 200 and me.json()["id"] == user.id
    refused = await client.post(LOGIN, headers=nginx_headers(make_certificate("cn-switch-unknown", 0x7C02)))
    assert refused.status_code == 401
    codes = await _codes(session_maker)
    assert "auth.certificate_login" not in codes and "user.login" not in codes


async def test_certificate_mismatch_is_written_and_published_with_authentication_off(client, db, headers, production,
                                                                                      session_maker, monkeypatch):
    """The alert for a stolen token never depends on a switch (owner, 2026-12-08)"""
    monkeypatch.setattr(settings.events, "enabled", True)
    own, other = make_certificate("cn-switch-own", 0x7D01), make_certificate("cn-switch-other", 0x7D02)
    post = await make_post(db)
    owner = await make_user(db, [Permissions.POST_VIEW], post_id=post.id)
    await make_certificate_row(db, owner, cert=own)
    await _everything_off(db)

    tokens = (await client.post(LOGIN, headers=nginx_headers(own))).json()
    stolen = await client.get(ME, headers={**nginx_headers(other),
                                           "Authorization": f"Bearer {tokens['access_token']}"})
    assert stolen.status_code == 401 and stolen.json()["code"] == "token_certificate_mismatch"

    assert await _codes(session_maker) == ["session.certificate_mismatch"]
    async with session_maker() as fresh:
        (audit_id,) = (await fresh.exec(select(AuditLog.id))).all()
        (event,) = (await fresh.exec(select(OutboxEvent).where(
            col(OutboxEvent.type) == EventType.SECURITY_CERTIFICATE_MISMATCH.value))).all()
    assert json.loads(event.payload) == {"audit_log_id": audit_id, "session_user_id": owner.id}


async def test_a_grant_is_written_with_access_off(client, db, headers, session_maker):
    admin = await make_admin(db)
    h = headers(admin)
    post = await make_post(db)
    target = await make_user(db, post_id=post.id)
    await _switch_off(client, h, "access")
    archived = await client.post(V1.path(UserRoutes.USER_ARCHIVE, user_id=(await make_user(db)).id), headers=h)
    assert archived.status_code == 200, archived.text
    made = await client.post(V1.path(RoleRoutes.ROOT), headers=h, json={
        "name": "switch_role", "display_name": "Switch role", "kind": "tree", "permission_ids": []})
    assert made.status_code == 201, made.text
    role = made.json()
    created = await client.post(V1.path(UserRoutes.USER_ASSIGNMENTS, user_id=target.id), headers=h,
                                json={"role_id": role["id"], "scope": {"kind": "post", "id": post.id}})
    assert created.status_code == 201, created.text
    assert await _codes(session_maker) == ["audit.settings_update", "role_assignment.create"]


async def test_a_permission_added_to_a_role_and_a_new_user_are_written_with_access_off(client, db, headers,
                                                                                       session_maker):
    """Owner, 2026-12-10: both widen what users may do (every holder of the role at once; the new user's base
    roles), so they are written like the grants"""
    admin = await make_admin(db)
    h = headers(admin)
    post = await make_post(db)
    role = await make_role(db, [Permissions.POST_VIEW])
    permission_id = (await db.exec(select(Permission.id).where(
        col(Permission.name) == Permissions.OBSERVATION_VIEW.value))).one()
    await _switch_off(client, h, "access")
    added = await client.put(V1.path(RoleRoutes.ROLE_PERMISSION_BY_ID, role_id=role.id, permission_id=permission_id),
                             headers=h)
    assert added.status_code == 200, added.text
    created = await client.post(V1.path(UserRoutes.ROOT), headers=h, data={
        "username": "switch_user", "username_alias": "Switch", "user_type": "operator", "post_id": str(post.id)})
    assert created.status_code == 200, created.text
    assert await _codes(session_maker) == ["audit.settings_update", "role.permission_add", "user.create"]


# ---------------------------------------------------------------- events never depend on a switch

async def test_every_mapped_category_still_publishes_with_everything_off(client, db, headers, session_maker,
                                                                         monkeypatch):
    """tests/conftest.py events_follow_audit works FROM audit rows: with a category off there is no row and that
    guard is silent. So here the other way round: with every switchable category off, writes of the four categories
    whose events are mapped (authentication, access, dictionaries, data) publish what they publish with it on."""
    monkeypatch.setattr(settings.events, "enabled", True)
    assert {event.category for event in AUDIT_EVENT_TYPES} == {
        AuditCategory.AUTHENTICATION, AuditCategory.ACCESS, AuditCategory.DICTIONARIES, AuditCategory.DATA}
    admin = await make_admin(db)
    h = headers(admin)
    post = await make_post(db)
    ids = await make_dictionary(db)
    author = await make_user(db, post_id=post.id)
    observation = await make_observation(db, author, post, ids["signal_type_id"])
    media = await make_media(db, observation, author)
    await _everything_off(db)

    async def published_by(call) -> list:
        before = len(await _published(session_maker))
        response = await call()
        assert response is None or response.status_code in (200, 201), response.text
        return (await _published(session_maker))[before:]

    async def login_and_logout():
        row = await AuthService.create_session(db, author)                              # user.login
        bearer = {"Authorization": f"Bearer {AuthService.session_tokens(author.id, row)[0]}"}
        return await client.post(V1.path(AuthRoutes.LOGOUT), headers=bearer)            # session.logout

    # authentication
    assert await published_by(login_and_logout) == ["session.changed", "session.changed"]
    # access: a user archived, a role created and archived
    target = await make_user(db, post_id=post.id)
    assert "user.changed" in await published_by(
        lambda: client.post(V1.path(UserRoutes.USER_ARCHIVE, user_id=target.id), headers=h))
    role_events = await published_by(lambda: client.post(V1.path(RoleRoutes.ROOT), headers=h, json={
        "name": "quiet_role", "display_name": "Quiet role", "kind": "tree", "permission_ids": []}))
    assert role_events == ["role.changed"]
    # dictionaries
    assert await published_by(lambda: client.post(V1.path(TagRoutes.CREATE), json={"name": "Quiet"}, headers=h)) \
        == ["dictionary.changed"]
    # data: an observation created, a media file archived
    assert await published_by(lambda: client.post(
        V1.path(ObservationRoutes.CREATE), json=observation_payload(post.id, ids["signal_type_id"]), headers=h)) \
        == ["observation.changed"]
    assert "media.changed" in await published_by(lambda: client.post(
        V1.path(MediaRoutes.MEDIA_ARCHIVE, media_id=media.id), headers=h))

    types = set(await _published(session_maker))
    assert {"session.changed", "user.changed", "role.changed", "dictionary.changed", "observation.changed",
            "media.changed"} <= types
    # and none of those writes left an audit row: everything that can be off is off
    assert await _codes(session_maker) == []
    async with session_maker() as fresh:
        assert len((await fresh.exec(select(Tag.id))).all()) == 2, "the tag of the dictionary and the new one"


async def test_the_settings_answer_names_what_stays_on(client, db, headers):
    h = headers(await make_admin(db))
    response = await client.patch(SETTINGS, json={"categories": [{"category": "access", "enabled": False}]},
                                  headers=h)
    assert response.status_code == 200, response.text
    access = next(item for item in response.json()["categories"] if item["category"] == "access")
    assert access["enabled"] is False
    assert set(access["always_written"]) == {event.code for event in ALWAYS_WRITTEN
                                             if event.category is AuditCategory.ACCESS}
