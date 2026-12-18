"""The settings of the audit log (part 6, task 7): the table audit_settings, GET / PATCH /audit-logs/settings
(audit.view; audit.view and audit.manage), the cache of the writers, the marks of the events no switch silences."""
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.roles.builtin import BUILTIN_ROLES
from app.backend.auth.roles.user_types import USER_TYPES
from app.backend.bootstrap.permissions import PERMISSION_LEVELS, PERMISSION_META
from app.backend.config import settings
from app.backend.enums.audit import ALWAYS_WRITTEN, SWITCHABLE, AuditCategory, AuditEvent, is_switchable
from app.backend.enums.events import AUDIT_EVENT_TYPES
from app.backend.enums.general import BuiltinRole, PermissionLevel, Permissions, UserType
from app.backend.enums.routes import AuditRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.audit_settings import AuditSetting
from app.backend.services.audit import settings as audit_settings
from app.backend.services.audit.settings import (
    SETTINGS_CACHE_TTL_SECONDS,
    load_audit_settings,
    read_audit_settings,
    seed_audit_settings,
)
from tests.audit.helpers import make_auditor
from tests.helpers import make_admin, make_user

SETTINGS = V1.path(AuditRoutes.SETTINGS)
EVENTS = V1.path(AuditRoutes.EVENTS)
MIN_DAYS = settings.audit.min_purge_age_days


def _by_category(body: dict) -> dict:
    return {item["category"]: item for item in body["categories"]}


async def _patch(client, h, *categories):
    return await client.patch(SETTINGS, json={"categories": list(categories)}, headers=h)


async def _rows(db, event: AuditEvent) -> list:
    return list((await db.exec(select(AuditLog).where(col(AuditLog.event) == event.code)
                               .order_by(col(AuditLog.id)))).all())


# ---------------------------------------------------------------- catalog

def test_always_written_names_whole_events_of_switchable_categories():
    """The owner's list (2026-12-10): the certificate mismatch, the grant events, and every event whose row is the
    only record of rows removed for good (migration.table_drop since 043), and the two writes that widen rights like a grant (role.permission_add,
    user.create)"""
    assert ALWAYS_WRITTEN == {
        AuditEvent.SESSION_CERTIFICATE_MISMATCH,
        AuditEvent.ROLE_ASSIGNMENT_CREATE, AuditEvent.ROLE_ASSIGNMENT_DELETE,
        AuditEvent.SYSTEM_ROLE_ASSIGNMENT_CREATE, AuditEvent.SYSTEM_ROLE_ASSIGNMENT_DELETE,
        AuditEvent.ROLE_DELETE, AuditEvent.ROLE_PERMISSION_REMOVE, AuditEvent.ROLE_UPDATE, AuditEvent.USER_UPDATE,
        AuditEvent.MIGRATION_TABLE_DROP, AuditEvent.ROLE_PERMISSION_ADD, AuditEvent.USER_CREATE,
    }
    grants = {event for event in AuditEvent
              if event.code.startswith(("role_assignment.", "system_role_assignment."))}
    assert grants <= ALWAYS_WRITTEN
    # an event of the category audit needs no place in the set: the category is never off
    assert all(event.category in SWITCHABLE for event in ALWAYS_WRITTEN)
    # the data-out events and the login attempts follow their category
    for event in (AuditEvent.OBSERVATION_REPORT_EXPORT, AuditEvent.USER_CERTIFICATE_EXPORT, AuditEvent.MEDIA_SHARE,
                  AuditEvent.AUTH_CERTIFICATE_LOGIN, AuditEvent.SESSION_END):
        assert is_switchable(event)


def test_the_new_audit_events_are_always_on_and_publish_no_event():
    """R3: the events of the log's own management stay out of AUDIT_EVENT_TYPES"""
    assert AuditEvent.AUDIT_SETTINGS_UPDATE.category is AuditCategory.AUDIT
    assert not is_switchable(AuditEvent.AUDIT_SETTINGS_UPDATE)
    assert not any(event.category is AuditCategory.AUDIT for event in AUDIT_EVENT_TYPES)


def test_audit_manage_is_a_system_permission_of_the_system_administrator_only():
    name = Permissions.AUDIT_MANAGE.value
    assert PERMISSION_LEVELS[name] is PermissionLevel.SYSTEM
    display_name, description = PERMISSION_META[name]
    assert display_name and description
    assert name in BUILTIN_ROLES[BuiltinRole.SYSTEM_ADMINISTRATOR].permissions
    assert name not in BUILTIN_ROLES[BuiltinRole.AUDITOR].permissions
    for user_type, spec in USER_TYPES.items():
        assert (name in spec.system_boundary) == (user_type is UserType.SYSTEM_ADMINISTRATOR)
        assert name not in spec.tree_boundary


async def test_events_mark_what_cannot_be_switched_off(client, db, headers):
    h = headers(await make_admin(db))
    events = {item["code"]: item for item in (await client.get(EVENTS, headers=h)).json()}
    assert set(events) == {event.code for event in AuditEvent}
    for event in AuditEvent:
        item = events[event.code]
        assert item["always_written"] is (event in ALWAYS_WRITTEN), event.code
        assert item["switchable"] is (event.category in SWITCHABLE and event not in ALWAYS_WRITTEN), event.code
    assert events["session.certificate_mismatch"] == {
        "code": "session.certificate_mismatch", "category": "authentication", "switchable": False,
        "always_written": True, "title": AuditEvent.SESSION_CERTIFICATE_MISMATCH.title}
    assert events["user.login"]["switchable"] is True and events["user.login"]["always_written"] is False
    assert events["audit.settings_update"]["switchable"] is False


# ---------------------------------------------------------------- reading

async def test_defaults_are_all_on_without_retention(client, db, headers):
    h = headers(await make_admin(db))
    response = await client.get(SETTINGS, headers=h)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["min_purge_age_days"] == MIN_DAYS == 180
    assert body["cache_seconds"] == SETTINGS_CACHE_TTL_SECONDS == 15
    assert [item["category"] for item in body["categories"]] == [category.value for category in AuditCategory]
    for item in body["categories"]:
        assert item["enabled"] is True and item["retention_days"] is None
        assert item["updated_at"] is None and item["updated_by"] is None
        assert item["switchable"] is (item["category"] != "audit")
    by_category = _by_category(body)
    assert by_category["authentication"]["always_written"] == ["session.certificate_mismatch"]
    assert set(by_category["access"]["always_written"]) == {
        event.code for event in ALWAYS_WRITTEN if event.category is AuditCategory.ACCESS}
    assert by_category["reads"]["always_written"] == [] and by_category["audit"]["always_written"] == []


async def test_seeding_adds_the_missing_rows_once(db):
    db.add(AuditSetting(category="reads", enabled=False, retention_days=400))
    await db.commit()
    assert await seed_audit_settings(db) == len(AuditCategory) - 1
    await db.commit()
    assert await seed_audit_settings(db) == 0
    stored = await read_audit_settings(db)
    assert stored.enabled(AuditCategory.READS) is False and stored.retention_days(AuditCategory.READS) == 400
    assert all(stored.enabled(category) for category in AuditCategory if category is not AuditCategory.READS)


async def test_the_auditor_reads_the_settings_and_cannot_change_them(client, db, headers):
    h = headers(await make_auditor(db))
    assert (await client.get(SETTINGS, headers=h)).status_code == 200
    refused = await _patch(client, h, {"category": "reads", "enabled": False})
    assert refused.status_code == 403, refused.text
    assert refused.json()["missing"] == ["audit.manage"]
    assert (await read_audit_settings(db)).enabled(AuditCategory.READS)

    nobody = headers(await make_user(db))
    assert (await client.get(SETTINGS, headers=nobody)).status_code == 403
    # audit.view_scope (the scoped reader) is no reader of the settings
    scoped = headers(await make_user(db, [Permissions.AUDIT_VIEW_SCOPE], user_type=UserType.ADMINISTRATOR))
    assert (await client.get(SETTINGS, headers=scoped)).status_code == 403


# ---------------------------------------------------------------- changing

async def test_patch_changes_the_categories_sent_and_writes_one_row(client, db, headers):
    admin = await make_admin(db)
    h = headers(admin)
    response = await _patch(client, h, {"category": "reads", "enabled": False},
                            {"category": "data", "retention_days": MIN_DAYS + 20})
    assert response.status_code == 200, response.text
    by_category = _by_category(response.json())
    assert by_category["reads"]["enabled"] is False and by_category["reads"]["retention_days"] is None
    assert by_category["data"]["enabled"] is True and by_category["data"]["retention_days"] == MIN_DAYS + 20
    assert by_category["reads"]["updated_by"] == admin.id and by_category["reads"]["updated_at"]
    assert by_category["structure"]["updated_by"] is None
    assert _by_category((await client.get(SETTINGS, headers=h)).json()) == by_category

    (row,) = await _rows(db, AuditEvent.AUDIT_SETTINGS_UPDATE)
    assert row.category == "audit" and row.user_id == admin.id and row.scope_key is None
    assert row.params == {"category_names": ["reads", "data"]}
    assert row.old_values == {"reads": {"enabled": True, "retention_days": None},
                              "data": {"enabled": True, "retention_days": None}}
    assert row.new_values == {"reads": {"enabled": False, "retention_days": None},
                              "data": {"enabled": True, "retention_days": MIN_DAYS + 20}}
    assert row.request_id == response.headers["X-Request-ID"]

    # the row reads back as its event
    (entry,) = (await client.get(V1.path(AuditRoutes.ROOT), params={"events": "audit.settings_update"},
                                 headers=h)).json()
    assert entry["params"] == {"category_names": ["reads", "data"]}


async def test_members_left_out_stay_and_null_clears_the_retention(client, db, headers):
    h = headers(await make_admin(db))
    await _patch(client, h, {"category": "reads", "enabled": False, "retention_days": MIN_DAYS})
    kept = await _patch(client, h, {"category": "reads", "enabled": True})
    assert _by_category(kept.json())["reads"]["retention_days"] == MIN_DAYS
    cleared = await _patch(client, h, {"category": "reads", "retention_days": None})
    assert cleared.status_code == 200, cleared.text
    assert _by_category(cleared.json())["reads"] == {**_by_category(kept.json())["reads"], "retention_days": None,
                                                    "updated_at": _by_category(cleared.json())["reads"]["updated_at"]}
    assert len(await _rows(db, AuditEvent.AUDIT_SETTINGS_UPDATE)) == 3


async def test_a_request_that_changes_nothing_writes_no_row(client, db, headers):
    h = headers(await make_admin(db))
    response = await _patch(client, h, {"category": "reads", "enabled": True}, {"category": "data"})
    assert response.status_code == 200, response.text
    assert await _rows(db, AuditEvent.AUDIT_SETTINGS_UPDATE) == []
    assert _by_category(response.json())["reads"]["updated_at"] is None


async def test_the_audit_category_cannot_be_switched_off(client, db, headers):
    h = headers(await make_admin(db))
    response = await _patch(client, h, {"category": "reads", "enabled": False},
                            {"category": "audit", "enabled": False})
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "audit_category_not_switchable" and body["category_name"] == "audit"
    assert (await read_audit_settings(db)).enabled(AuditCategory.READS), "nothing of the request was applied"
    # its retention can be set like any other
    kept = await _patch(client, h, {"category": "audit", "enabled": True, "retention_days": MIN_DAYS})
    assert kept.status_code == 200 and _by_category(kept.json())["audit"]["retention_days"] == MIN_DAYS


async def test_a_retention_below_the_minimum_age_is_refused(client, db, headers, monkeypatch):
    h = headers(await make_admin(db))
    response = await _patch(client, h, {"category": "reads", "retention_days": MIN_DAYS - 1})
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "audit_purge_too_recent"
    assert body["category_name"] == "reads" and body["min_days"] == MIN_DAYS
    assert (await _patch(client, h, {"category": "reads", "retention_days": MIN_DAYS})).status_code == 200
    # one setting for every category (MYSETTINGS_AUDIT__MIN_PURGE_AGE_DAYS)
    monkeypatch.setattr(settings.audit, "min_purge_age_days", 30)
    for category in AuditCategory:
        assert (await _patch(client, h, {"category": category.value, "retention_days": 30})).status_code == 200
        refused = await _patch(client, h, {"category": category.value, "retention_days": 29})
        assert refused.json()["min_days"] == 30


@pytest.mark.parametrize("body, code", [
    ({"categories": []}, "too_short"),
    ({"categories": [{"category": "reads"}, {"category": "reads", "enabled": False}]}, "audit_categories_duplicate"),
    ({"categories": [{"category": "nothing", "enabled": False}]}, "enum"),
    ({"categories": [{"category": "reads", "enabled": None}]}, "value_null"),
    ({"categories": [{"category": "reads", "retention_days": 0}]}, "greater_than_equal"),
    ({"categories": [{"category": "reads", "is_deleted": True}]}, "extra_forbidden"),
])
async def test_invalid_bodies_are_field_errors(client, db, headers, body, code):
    response = await client.patch(SETTINGS, json=body, headers=headers(await make_admin(db)))
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "validation_error"
    assert [error["code"] for error in response.json()["errors"]] == [code]


# ---------------------------------------------------------------- the cache of the writers

async def test_writers_cache_the_settings_and_the_changing_process_sees_its_change_at_once(client, db, headers,
                                                                                         monkeypatch):
    h = headers(await make_admin(db))
    assert (await load_audit_settings(db)).enabled(AuditCategory.READS)
    # a change made by another process: this one keeps its cached value until the cache expires
    db.add(AuditSetting(category="reads", enabled=False))
    await db.commit()
    assert (await load_audit_settings(db)).enabled(AuditCategory.READS)
    clock = audit_settings.time.monotonic()
    monkeypatch.setattr(audit_settings.time, "monotonic", lambda: clock + SETTINGS_CACHE_TTL_SECONDS + 1)
    assert not (await load_audit_settings(db)).enabled(AuditCategory.READS)
    monkeypatch.undo()
    # a change through this process is seen by its writers at once
    assert (await _patch(client, h, {"category": "reads", "enabled": True})).status_code == 200
    assert (await load_audit_settings(db)).enabled(AuditCategory.READS)


@pytest.mark.separate_connections
async def test_the_settings_are_read_on_a_session_of_their_own(db, session_maker, own_settings_engine):
    """As in production: the caller's session is not touched (no statement, no flush of its pending rows)"""
    db.add(AuditSetting(category="reads", enabled=False))
    await db.commit()
    async with session_maker() as session:
        session.add(AuditSetting(category="data", enabled=False))       # pending, not flushed
        loaded = await load_audit_settings(session)
        assert not loaded.enabled(AuditCategory.READS) and loaded.enabled(AuditCategory.DATA)
        assert len(session.new) == 1, "the pending row was not flushed: the read was not the caller's"
        await session.rollback()


async def test_a_category_of_a_newer_release_is_left_out(db):
    db.add(AuditSetting(category="future", enabled=False))
    await db.commit()
    stored = await read_audit_settings(db)
    assert set(stored.categories) == set(AuditCategory)
