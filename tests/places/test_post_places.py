"""A post and its place (part 3, task 5): POST /posts and PUT /posts/{id} with place_id / place_text / place_parent_id"""
import json

from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import PostRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.pending_move import PendingMove
from app.backend.models.place import Place
from app.backend.models.post import Post
from tests.helpers import assign, make_admin, make_group, make_place, make_post, make_role, make_user
from tests.media_helpers import make_move_body, make_move_scene, move_post_url

POSTS = V1.path(PostRoutes.ROOT)


def _body(code: str, **extra) -> dict:
    return {"name": f"Post {code}", "code": code, **extra}


async def _hierarchy(db):
    """Vinnytsia oblast > Vinnytsia raion > Vinnytsia hromada > Vinnytsia city (settlement)"""
    oblast = await make_place(db, "Vinnytska", level="oblast")
    raion = await make_place(db, "Vinnytskyi", level="raion", parent=oblast)
    hromada = await make_place(db, "Vinnytska miska", level="hromada", parent=raion)
    city = await make_place(db, "Vinnytsia", level="settlement", parent=hromada)
    return oblast, raion, hromada, city


async def _places_named(db, name: str) -> list:
    return list((await db.exec(select(Place).where(col(Place.name) == name).execution_options(
        populate_existing=True))).all())


async def test_place_id_derives_the_region_and_the_city(client, db, headers):
    admin = await make_admin(db)
    oblast, _, _, city = await _hierarchy(db)
    created = await client.post(POSTS, json=_body("PL-1", place_id=city.id), headers=headers(admin))
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["place"]["id"] == city.id and body["place"]["name"] == "Vinnytsia"
    assert body["place"]["oblast"]["name"] == "Vinnytska"
    assert body["region"] == "Vinnytska" and body["city"] == "Vinnytsia"


async def test_neither_place_field_is_422_and_both_is_422(client, db, headers):
    admin = await make_admin(db)
    city = await make_place(db)
    neither = await client.post(POSTS, json=_body("PL-2"), headers=headers(admin))
    assert neither.status_code == 422 and neither.json()["errors"][0]["code"] == "place_required", neither.text
    both = await client.post(POSTS, json=_body("PL-3", place_id=city.id, place_text="Somewhere"), headers=headers(admin))
    assert both.status_code == 422 and both.json()["errors"][0]["code"] == "place_conflict", both.text
    orphan = await client.post(POSTS, json=_body("PL-4", place_id=city.id, place_parent_id=city.id),
                               headers=headers(admin))
    assert orphan.status_code == 422 and orphan.json()["errors"][0]["code"] == "place_parent_needs_text", orphan.text
    assert (await db.exec(select(Post).where(col(Post.code).in_(["PL-2", "PL-3", "PL-4"])))).all() == []


async def test_a_unique_text_binds_the_place_and_apostrophes_match(client, db, headers):
    admin = await make_admin(db)
    place = await make_place(db, "Kam’ianka")
    for index, text in enumerate(("Kam'ianka", "  kamʼianka ", "KAM`IANKA")):
        created = await client.post(POSTS, json=_body(f"PL-5{index}", place_text=text), headers=headers(admin))
        assert created.status_code == 200 and created.json()["place"]["id"] == place.id, created.text
    assert len(await _places_named(db, "Kam’ianka")) == 1


async def test_an_ambiguous_text_answers_the_candidates_and_the_parent_chooses(client, db, headers):
    admin = await make_admin(db)
    oblast = await make_place(db, "Oblast X", level="oblast")
    raion = await make_place(db, "Raion X", level="raion", parent=oblast)
    first = await make_place(db, "Hromada One", level="hromada", parent=raion)
    second = await make_place(db, "Hromada Two", level="hromada", parent=raion)
    one = await make_place(db, "Kamianka", parent=first)
    await make_place(db, "Kamianka", parent=second)

    refused = await client.post(POSTS, json=_body("PL-6", place_text="Kamianka"), headers=headers(admin))
    assert refused.status_code == 409 and refused.json()["code"] == "place_ambiguous", refused.text
    candidates = refused.json()["candidates"]
    assert len(candidates) == 2 and all(item["path"] for item in candidates)
    assert (await db.exec(select(Post).where(col(Post.code) == "PL-6"))).first() is None

    chosen = await client.post(POSTS, json=_body("PL-6", place_text="Kamianka", place_parent_id=first.id),
                               headers=headers(admin))
    assert chosen.status_code == 200 and chosen.json()["place"]["id"] == one.id, chosen.text


async def test_a_new_name_creates_a_manual_settlement_with_audit_and_event(client, db, headers, monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)
    admin = await make_admin(db)
    created = await client.post(POSTS, json=_body("PL-7", place_text="Nova Hora"), headers=headers(admin))
    assert created.status_code == 200, created.text
    (place,) = await _places_named(db, "Nova Hora")
    assert place.source == "manual" and place.level == "settlement" and place.code is None
    assert created.json()["place"]["id"] == place.id and created.json()["city"] == "Nova Hora"
    audit = (await db.exec(select(AuditLog).where(col(AuditLog.event) == AuditEvent.PLACE_CREATE.code)
                           .execution_options(populate_existing=True))).all()
    assert len(audit) == 1 and str(audit[0].resource_id) == str(place.id)
    events = (await db.exec(select(OutboxEvent).execution_options(populate_existing=True))).all()
    assert "dictionary.changed" in [row.type for row in events]
    assert [json.loads(row.payload) for row in events if row.type == "dictionary.changed"] == [{"dictionary": "places"}]


async def test_a_caller_without_place_create_gets_403_and_nothing_is_written(client, db, headers):
    group, home = await make_group(db), await make_group(db)
    # an administrator of another group: place.create is held at its home, not where the post is created
    user = await make_user(db, user_type=UserType.ADMINISTRATOR, home_group_id=home.id)
    await assign(db, user, await make_role(db, [P.POST_VIEW, P.POST_CREATE]), Node.group(group.id))
    refused = await client.post(POSTS, json=_body("PL-8", group_id=group.id, place_text="Hidden town"),
                                headers=headers(user))
    assert refused.status_code == 403, refused.text
    assert await _places_named(db, "Hidden town") == []
    assert (await db.exec(select(Post).where(col(Post.code) == "PL-8"))).first() is None
    # an existing place needs no place.create
    city = await make_place(db)
    bound = await client.post(POSTS, json=_body("PL-8", group_id=group.id, place_id=city.id), headers=headers(user))
    assert bound.status_code == 200, bound.text


async def test_an_archived_place_is_refused_for_a_new_binding_but_an_existing_one_stays(client, db, headers):
    admin = await make_admin(db)
    gone = await make_place(db, "Gone village", source="manual")
    other = await make_place(db)
    post = await make_post(db)
    post.place_id = gone.id
    db.add(post)
    gone.is_deleted = True
    db.add(gone)
    await db.commit()

    refused = await client.post(POSTS, json=_body("PL-9", place_id=gone.id), headers=headers(admin))
    assert refused.status_code == 409 and refused.json()["code"] == "place_archived", refused.text
    kept = await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=post.id), json={"name": "Renamed"},
                            headers=headers(admin))
    assert kept.status_code == 200 and kept.json()["place"]["id"] == gone.id, kept.text
    moved = await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=post.id), json={"place_id": other.id},
                             headers=headers(admin))
    assert moved.status_code == 200 and moved.json()["place"]["id"] == other.id, moved.text
    back = await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=post.id), json={"place_id": gone.id},
                            headers=headers(admin))
    assert back.status_code == 409 and back.json()["code"] == "place_archived", back.text


async def test_put_without_place_fields_keeps_the_place_and_null_is_refused(client, db, headers):
    admin = await make_admin(db)
    city = await make_place(db)
    post = await make_post(db)
    post.place_id = city.id
    db.add(post)
    await db.commit()
    url = V1.path(PostRoutes.POST_BY_ID, post_id=post.id)
    assert (await client.put(url, json={"description": "x"}, headers=headers(admin))).json()["place"]["id"] == city.id
    null = await client.put(url, json={"place_id": None}, headers=headers(admin))
    assert null.status_code == 422 and null.json()["errors"][0]["code"] == "value_null", null.text
    text = await client.put(url, json={"place_text": "Brand new place"}, headers=headers(admin))
    assert text.status_code == 200 and text.json()["place"]["name"] == "Brand new place", text.text


async def test_a_waiting_move_with_a_place_is_move_not_alone(client, db, headers, storage):
    scene = await make_move_scene(client, db, headers)
    city = await make_place(db)
    refused = await client.put(move_post_url(scene.post), json=make_move_body(scene, place_id=city.id),
                               headers=headers(scene.admin))
    assert refused.status_code == 422 and refused.json()["code"] == "move_not_alone", refused.text
    assert (await db.exec(select(PendingMove))).all() == []
    await db.refresh(scene.post)
    assert scene.post.place_id is None


async def test_latin_text_is_not_transliterated(client, db, headers):
    admin = await make_admin(db)
    await make_place(db, "Львів")
    created = await client.post(POSTS, json=_body("PL-10", place_text="Lviv"), headers=headers(admin))
    assert created.status_code == 200, created.text
    assert created.json()["place"]["name"] == "Lviv"
    assert len(await _places_named(db, "Lviv")) == 1


async def test_the_retry_after_a_taken_place_name_works_with_a_move(client, db, headers, monkeypatch):
    """A refused new place name rolls the request back and runs the update once more: the move of the same request is
    admitted again and nothing reads the expired caller row"""
    from app.backend.api.v1 import posts as posts_module
    from app.backend.enums.errors import ErrorCode
    from app.backend.errors.coded import CodedError

    admin = await make_admin(db)
    group_a, group_b = await make_group(db), await make_group(db)
    post = await make_post(db, group_id=group_a.id)
    real = posts_module.place_for_write
    calls = []

    async def once_taken(session, target, actor_id):
        calls.append(1)
        if len(calls) == 1:
            raise CodedError(ErrorCode.PLACE_NAME_TAKEN)
        return await real(session, target, actor_id)

    monkeypatch.setattr(posts_module, "place_for_write", once_taken)
    response = await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=post.id), headers=headers(admin), json={
        "group_id": group_b.id, "expected_group_id": group_a.id, "place_text": "Retryville"})
    assert response.status_code == 200, response.text
    assert len(calls) == 2 and response.json()["group_id"] == group_b.id and response.json()["place"]["name"] == "Retryville"


async def test_a_manual_place_without_a_parent_keeps_the_stored_region(client, db, headers):
    """The place's own name is the region only for an oblast (and Kyiv, Sevastopol); otherwise the text on the post,
    in the response and in the region filter alike (ASCII: SQLite lowers only ASCII)"""
    admin = await make_admin(db)
    created = await client.post(POSTS, json=_body("R1", place_text="Neznanka", region="Sumska Oblast"),
                                headers=headers(admin))
    assert created.status_code == 200, created.text
    assert created.json()["region"] == "Sumska Oblast" and created.json()["place"]["name"] == "Neznanka"
    found = await client.get(POSTS, params={"region": "Sumska Oblast"}, headers=headers(admin))
    assert [post["code"] for post in found.json()] == ["R1"], found.text
    by_place_name = await client.get(POSTS, params={"region": "Neznanka"}, headers=headers(admin))
    assert by_place_name.json() == []
    oblast = await make_place(db, "Sumska oblast", level="oblast")
    other = await client.post(POSTS, json=_body("R2", place_id=oblast.id, region="old text"), headers=headers(admin))
    assert other.json()["region"] == "Sumska oblast"


async def test_a_move_without_rights_answers_403_before_an_archived_place_409(client, db, headers):
    group_a, group_b = await make_group(db), await make_group(db)
    post = await make_post(db, group_id=group_a.id)
    archived = await make_place(db, "Gone", source="manual")
    archived.is_deleted = True
    db.add(archived)
    await db.commit()
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    role = await make_role(db, [P.POST_VIEW, P.POST_UPDATE])
    await assign(db, user, role, Node.group(group_a.id))
    response = await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=post.id), headers=headers(user), json={
        "group_id": group_b.id, "expected_group_id": group_a.id, "place_id": archived.id})
    assert response.status_code == 403, response.text
