"""The places routes (part 3, task 6): search, children, editions, and the writes of places added by hand"""
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.roles.user_types import USER_TYPES
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import PlaceRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.place import Place
from app.backend.models.post import Post
from tests.helpers import make_admin, make_place, make_post, make_user

ROOT = V1.path(PlaceRoutes.ROOT)


def _one(place_id: int, route=PlaceRoutes.PLACE_BY_ID) -> str:
    return V1.path(route, place_id=place_id)


async def _tree(db):
    oblast = await make_place(db, "Lvivska", level="oblast")
    raion = await make_place(db, "Lvivskyi", level="raion", parent=oblast)
    hromada = await make_place(db, "Lvivska miska", level="hromada", parent=raion)
    city = await make_place(db, "Lviv", level="settlement", parent=hromada)
    village = await make_place(db, "Lvivka", level="settlement", parent=hromada)
    return oblast, raion, hromada, city, village


async def _audit(db, event: AuditEvent) -> list:
    return list((await db.exec(select(AuditLog).where(col(AuditLog.event) == event.code)
                               .execution_options(populate_existing=True))).all())


async def test_search_ranks_the_prefix_and_the_settlement_first_with_the_path(client, db, headers):
    user = await make_user(db)
    oblast, raion, hromada, city, village = await _tree(db)
    found = await client.get(ROOT, params={"q": "lviv"}, headers=headers(user))
    assert found.status_code == 200, found.text
    names = [item["name"] for item in found.json()]
    assert names[:2] == ["Lviv", "Lvivka"] and set(names) >= {"Lvivska", "Lvivskyi", "Lvivska miska"}
    first = found.json()[0]
    assert [item["name"] for item in first["path"]] == ["Lvivska", "Lvivskyi", "Lvivska miska"]
    short = await client.get(ROOT, params={"q": "l"}, headers=headers(user))
    assert short.status_code == 422, short.text


async def test_search_filters_narrow_and_never_fail(client, db, headers):
    user = await make_user(db)
    oblast, raion, hromada, city, village = await _tree(db)
    by_level = await client.get(ROOT, params={"level": "oblast"}, headers=headers(user))
    assert [item["id"] for item in by_level.json()] == [oblast.id]
    under = await client.get(ROOT, params={"parent_id": hromada.id}, headers=headers(user))
    assert {item["id"] for item in under.json()} == {city.id, village.id}
    area = await client.get(ROOT, params={"place_ids": [raion.id]}, headers=headers(user))
    assert {item["id"] for item in area.json()} >= {raion.id, hromada.id, city.id}
    none = await client.get(ROOT, params={"place_ids": [999999]}, headers=headers(user))
    assert none.status_code == 200 and none.json() == []


async def test_children_get_and_editions(client, db, headers):
    user = await make_user(db)
    oblast, raion, hromada, city, village = await _tree(db)
    children = await client.get(_one(hromada.id, PlaceRoutes.PLACE_CHILDREN), headers=headers(user))
    assert [item["name"] for item in children.json()] == ["Lviv", "Lvivka"]
    one = await client.get(_one(city.id), headers=headers(user))
    assert one.status_code == 200 and [item["name"] for item in one.json()["path"]] == ["Lvivska", "Lvivskyi", "Lvivska miska"], one.text
    missing = await client.get(_one(999999), headers=headers(user))
    assert missing.status_code == 404 and missing.json()["code"] == "place_not_found"
    absent = await client.get(_one(999999, PlaceRoutes.PLACE_CHILDREN), headers=headers(user))
    assert absent.status_code == 404
    editions = await client.get(V1.path(PlaceRoutes.EDITIONS), headers=headers(user))
    assert editions.status_code == 200 and editions.json() == []


async def test_include_deleted_needs_place_archive(client, db, headers):
    user = await make_user(db)
    admin = await make_admin(db)
    gone = await make_place(db, "Gone", source="manual")
    gone.is_deleted = True
    db.add(gone)
    await db.commit()
    refused = await client.get(ROOT, params={"include_deleted": "true"}, headers=headers(user))
    assert refused.status_code == 403, refused.text
    assert [i["id"] for i in (await client.get(ROOT, headers=headers(admin))).json()] == []
    shown = await client.get(ROOT, params={"include_deleted": "true"}, headers=headers(admin))
    assert [i["id"] for i in shown.json()] == [gone.id]


async def test_an_administrator_creates_a_place_and_an_operator_cannot(client, db, headers, monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)
    admin = await make_admin(db)
    oblast, raion, hromada, city, village = await _tree(db)
    created = await client.post(ROOT, json={"name": "Nove selo", "parent_id": hromada.id, "latitude": "49.5",
                                            "longitude": "24.0"}, headers=headers(admin))
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["source"] == "manual" and body["level"] == "settlement" and body["code"] is None
    assert [item["name"] for item in body["path"]] == ["Lvivska", "Lvivskyi", "Lvivska miska"]
    (row,) = await _audit(db, AuditEvent.PLACE_CREATE)
    assert row.params["via"] == "api"
    events = (await db.exec(select(OutboxEvent).execution_options(populate_existing=True))).all()
    assert [e.type for e in events] == ["dictionary.changed"]
    again = await client.post(ROOT, json={"name": "nove  SELO", "parent_id": hromada.id}, headers=headers(admin))
    assert again.status_code == 409 and again.json()["code"] == "place_name_taken", again.text
    under_settlement = await client.post(ROOT, json={"name": "X", "parent_id": city.id}, headers=headers(admin))
    assert under_settlement.status_code == 422, under_settlement.text
    operator = await make_user(db, user_type=UserType.OPERATOR)
    denied = await client.post(ROOT, json={"name": "Other"}, headers=headers(operator))
    assert denied.status_code == 403, denied.text


async def test_place_create_is_in_the_boundary_of_the_administrator_types_only(db):
    holders = {kind for kind, spec in USER_TYPES.items() if P.PLACE_CREATE.value in spec.allowed_permissions}
    assert holders == {UserType.ADMINISTRATOR, UserType.SYSTEM_ADMINISTRATOR}
    for permission in (P.PLACE_UPDATE, P.PLACE_ARCHIVE):
        assert not any(permission.value in spec.allowed_permissions for kind, spec in USER_TYPES.items()
                       if kind is not UserType.SYSTEM_ADMINISTRATOR)


async def test_patch_renames_a_manual_place_and_refuses_the_codifier(client, db, headers):
    admin = await make_admin(db)
    oblast, raion, hromada, city, village = await _tree(db)
    manual = await make_place(db, "Old name", parent=hromada, source="manual")
    renamed = await client.patch(_one(manual.id), json={"name": "New name"}, headers=headers(admin))
    assert renamed.status_code == 200 and renamed.json()["name"] == "New name", renamed.text
    await db.refresh(manual)
    assert manual.name_search == "new name" and manual.manual_key
    assert len(await _audit(db, AuditEvent.PLACE_UPDATE)) == 1
    codifier = await client.patch(_one(city.id), json={"name": "X"}, headers=headers(admin))
    assert codifier.status_code == 409 and codifier.json()["code"] == "place_from_codifier", codifier.text
    taken = await make_place(db, "Taken", parent=hromada, source="manual")
    clash = await client.patch(_one(taken.id), json={"name": "new name"}, headers=headers(admin))
    assert clash.status_code == 409 and clash.json()["code"] == "place_name_taken", clash.text
    pair = await client.patch(_one(manual.id), json={"latitude": "49.5"}, headers=headers(admin))
    assert pair.status_code == 422, pair.text


async def test_archive_and_restore(client, db, headers):
    admin = await make_admin(db)
    manual = await make_place(db, "Temp", source="manual")
    codifier = await make_place(db, "From codifier")
    assert (await client.post(_one(codifier.id, PlaceRoutes.PLACE_ARCHIVE), headers=headers(admin))).json()["code"] == "place_from_codifier"
    early = await client.post(_one(manual.id, PlaceRoutes.PLACE_RESTORE), headers=headers(admin))
    assert early.status_code == 409 and early.json()["code"] == "place_not_archived", early.text
    archived = await client.post(_one(manual.id, PlaceRoutes.PLACE_ARCHIVE), headers=headers(admin))
    assert archived.status_code == 200 and archived.json()["is_deleted"] is True, archived.text
    twice = await client.post(_one(manual.id, PlaceRoutes.PLACE_ARCHIVE), headers=headers(admin))
    assert twice.status_code == 404, twice.text
    restored = await client.post(_one(manual.id, PlaceRoutes.PLACE_RESTORE), headers=headers(admin))
    assert restored.status_code == 200 and restored.json()["is_deleted"] is False, restored.text
    assert len(await _audit(db, AuditEvent.PLACE_ARCHIVE)) == 1 and len(await _audit(db, AuditEvent.PLACE_RESTORE)) == 1


async def test_merge_moves_the_posts_and_the_audit_lists_them(client, db, headers):
    admin = await make_admin(db)
    source = await make_place(db, "Duplicate", source="manual")
    target = await make_place(db, "Real one")
    posts = [await make_post(db) for _ in range(3)]
    for post in posts[:2]:
        post.place_id = source.id
        db.add(post)
    await db.commit()
    merged = await client.post(_one(source.id, PlaceRoutes.PLACE_MERGE), json={"target_id": target.id},
                               headers=headers(admin))
    assert merged.status_code == 200 and merged.json()["id"] == target.id, merged.text
    rows = (await db.exec(select(Post).where(col(Post.place_id) == target.id).execution_options(
        populate_existing=True))).all()
    assert sorted(p.id for p in rows) == sorted(p.id for p in posts[:2])
    await db.refresh(source)
    assert source.is_deleted is True
    (audit,) = await _audit(db, AuditEvent.PLACE_MERGE)
    params = audit.params
    assert sorted(params["moved_post_ids"]) == sorted(p.id for p in posts[:2]) and params["target_id"] == target.id


async def test_merge_refusals(client, db, headers):
    admin = await make_admin(db)
    source = await make_place(db, "Dup", source="manual")
    gone = await make_place(db, "Gone", source="manual")
    gone.is_deleted = True
    db.add(gone)
    codifier = await make_place(db, "Codifier")
    await db.commit()
    url = _one(source.id, PlaceRoutes.PLACE_MERGE)
    archived = await client.post(url, json={"target_id": gone.id}, headers=headers(admin))
    assert archived.status_code == 409 and archived.json()["code"] == "place_archived", archived.text
    same = await client.post(url, json={"target_id": source.id}, headers=headers(admin))
    assert same.status_code == 409 and same.json()["code"] == "place_merge_target", same.text
    unknown = await client.post(url, json={"target_id": 999999}, headers=headers(admin))
    assert unknown.status_code == 404, unknown.text
    from_codifier = await client.post(_one(codifier.id, PlaceRoutes.PLACE_MERGE), json={"target_id": source.id},
                                      headers=headers(admin))
    assert from_codifier.status_code == 409 and from_codifier.json()["code"] == "place_from_codifier"
    assert (await db.exec(select(Place).where(col(Place.id) == source.id))).one().is_deleted is False


async def test_a_rename_that_loses_the_race_for_a_name_answers_409(client, db, headers, monkeypatch):
    """Two requests passed the check of the name: the unique index of manual_key refuses the second flush"""
    from app.backend.api.v1 import places as places_module

    admin = await make_admin(db)
    await make_place(db, "Alpha", source="manual")
    other = await make_place(db, "Beta", source="manual")

    async def free(session, place_id, key):
        return None

    monkeypatch.setattr(places_module, "_check_key_free", free)
    clash = await client.patch(_one(other.id), json={"name": "alpha"}, headers=headers(admin))
    assert clash.status_code == 409 and clash.json()["code"] == "place_name_taken", clash.text


async def test_a_move_under_a_parent_with_a_lower_id_works(client, db, headers):
    admin = await make_admin(db)
    oblast, raion, hromada, city, village = await _tree(db)
    manual = await make_place(db, "Mover", source="manual")
    assert hromada.id < manual.id
    moved = await client.patch(_one(manual.id), json={"parent_id": hromada.id}, headers=headers(admin))
    assert moved.status_code == 200, moved.text
    missing = await client.patch(_one(manual.id), json={"parent_id": 1}, headers=headers(admin))
    assert missing.status_code in (200, 404, 422)
