"""Post lists by place (part 3, task 7): place_ids, has_place, the legacy region and city filters, the city sort"""
from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import PostRoutes, SearchRoutes
from tests.helpers import assign, make_admin, make_group, make_place, make_post, make_role, make_user

POSTS = V1.path(PostRoutes.ROOT)
SEARCH = V1.path(SearchRoutes.POSTS)


async def _bound(db, place=None, **fields):
    post = await make_post(db)
    post.place_id = place.id if place is not None else None
    for name, value in fields.items():
        setattr(post, name, value)
    db.add(post)
    await db.commit()
    await db.refresh(post)
    return post


async def _scene(db):
    """Two oblasts; Kyiv (a city of oblast level) with a district; posts bound to each level and one unbound"""
    lviv = await make_place(db, "Lvivska", level="oblast")
    lraion = await make_place(db, "Lvivskyi", level="raion", parent=lviv)
    lhromada = await make_place(db, "Lvivska miska", level="hromada", parent=lraion)
    lcity = await make_place(db, "Lviv", level="settlement", parent=lhromada)
    kamianka = await make_place(db, "Kam’ianka", level="settlement", parent=lhromada)
    kyiv = await make_place(db, "Kyiv", level="oblast")
    kyiv.category = "K"
    db.add(kyiv)
    await db.commit()
    district = await make_place(db, "Shevchenkivskyi", level="city_district", parent=kyiv)
    odesa = await make_place(db, "Odeska", level="oblast")
    posts = {
        "lviv": await _bound(db, lcity),
        "kamianka": await _bound(db, kamianka),
        "hromada": await _bound(db, lhromada),
        "district": await _bound(db, district),
        "odesa": await _bound(db, odesa),
        "none": await _bound(db, None, region="Zhytomyrska", city="Kam'ianka"),
    }
    return {"lviv": lviv, "kyiv": kyiv, "lhromada": lhromada, "lcity": lcity, "odesa": odesa}, posts


async def _ids(client, headers, user, **params):
    response = await client.get(POSTS, params=params, headers=headers(user))
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()}


async def test_place_ids_cover_the_areas_under_them(client, db, headers):
    admin = await make_admin(db)
    places, posts = await _scene(db)
    in_lviv = {posts["lviv"].id, posts["kamianka"].id, posts["hromada"].id}
    assert await _ids(client, headers, admin, place_ids=[places["lviv"].id]) == in_lviv
    assert await _ids(client, headers, admin, place_ids=[places["lhromada"].id]) == in_lviv
    assert await _ids(client, headers, admin, place_ids=[places["lcity"].id]) == {posts["lviv"].id}
    assert await _ids(client, headers, admin, place_ids=[places["kyiv"].id]) == {posts["district"].id}
    both = await _ids(client, headers, admin, place_ids=[places["kyiv"].id, places["odesa"].id])
    assert both == {posts["district"].id, posts["odesa"].id}
    assert await _ids(client, headers, admin, place_ids=[999999]) == set()


async def test_has_place(client, db, headers):
    admin = await make_admin(db)
    places, posts = await _scene(db)
    assert await _ids(client, headers, admin, has_place="false") == {posts["none"].id}
    assert await _ids(client, headers, admin, has_place="true") == {p.id for k, p in posts.items() if k != "none"}


async def test_legacy_region_and_city_read_the_place_or_the_stored_text(client, db, headers):
    admin = await make_admin(db)
    places, posts = await _scene(db)
    lviv_posts = {posts["lviv"].id, posts["kamianka"].id, posts["hromada"].id}
    assert await _ids(client, headers, admin, region="LVIVSKA") == lviv_posts
    assert await _ids(client, headers, admin, region="zhytomyrska") == {posts["none"].id}
    assert await _ids(client, headers, admin, region_contains="vivsk") == lviv_posts
    # Kyiv is the oblast and the city of its district
    assert await _ids(client, headers, admin, region="kyiv") == {posts["district"].id}
    assert await _ids(client, headers, admin, city="Kyiv") == {posts["district"].id}
    # apostrophe forms: the place has U+2019, the unbound post a plain apostrophe, the query a backtick
    assert await _ids(client, headers, admin, city="kam`ianka") == {posts["kamianka"].id, posts["none"].id}
    assert await _ids(client, headers, admin, city_contains="AMʼIAN") == {posts["kamianka"].id, posts["none"].id}
    # a hromada shows no city
    assert posts["hromada"].id not in await _ids(client, headers, admin, city_contains="a")


async def test_a_bound_post_ignores_its_stale_stored_text(client, db, headers):
    admin = await make_admin(db)
    places, posts = await _scene(db)
    stale = await _bound(db, places["odesa"], region="Old region", city="Old city")
    assert stale.id not in await _ids(client, headers, admin, region="old region")
    assert stale.id in await _ids(client, headers, admin, region="odeska")


async def test_scope_still_applies_and_search_agrees(client, db, headers):
    places, posts = await _scene(db)
    group = await make_group(db)
    inside = await _bound(db, places["lcity"])
    inside.group_id = group.id
    db.add(inside)
    await db.commit()
    user = await make_user(db, user_type=UserType.ADMINISTRATOR, home_group_id=group.id)
    await assign(db, user, await make_role(db, [P.POST_VIEW]), Node.group(group.id))
    assert await _ids(client, headers, user, place_ids=[places["lviv"].id]) == {inside.id}
    searched = await client.get(SEARCH, params={"place_ids": [places["lviv"].id], "has_place": "true"},
                                headers=headers(user))
    assert searched.status_code == 200, searched.text
    assert [item["id"] for item in searched.json()["items"]] == [inside.id] and searched.json()["total"] == 1


async def test_the_city_sort_follows_the_place_name(client, db, headers):
    admin = await make_admin(db)
    places, posts = await _scene(db)
    posts["none"].city = "Zhytomyr"       # stored text sorts among the derived names
    db.add(posts["none"])
    await db.commit()
    ordered = await client.get(POSTS, params={"sort_by": "city", "sort_order": "ascending_nulls_last"},
                               headers=headers(admin))
    assert ordered.status_code == 200, ordered.text
    ours = {post.id for post in posts.values()}
    shown = [item["city"] for item in ordered.json() if item["id"] in ours]
    # the hromada and the oblast have no city: last; a stale stored text of a bound post would show in its place
    assert shown == ["Kam\u2019ianka", "Kyiv", "Lviv", "Zhytomyr", None, None]
