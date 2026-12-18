"""Units, observations, media, statistics and the export by place (part 3, task 8)"""
import io

import openpyxl
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import (
    BrigadeRoutes,
    CorpsRoutes,
    MediaRoutes,
    ObservationRoutes,
    SearchRoutes,
    StatisticsRoutes,
)
from app.backend.models.post import Post
from tests.helpers import (
    assign,
    make_admin,
    make_dictionary,
    make_group,
    make_media,
    make_observation,
    make_place,
    make_post,
    make_role,
    make_user,
)


async def _scene(db):
    """Two oblasts with one settlement each; a corps with two brigades; posts a1, a2 (brigade A, oblast 1 and 2),
    b1 (brigade B, oblast 2), and one post without a place"""
    ids = await make_dictionary(db)
    lviv = await make_place(db, "Lvivska", level="oblast")
    lhromada = await make_place(db, "Lvivska hromada", level="hromada", parent=lviv)
    lcity = await make_place(db, "Lviv", parent=lhromada)
    odesa = await make_place(db, "Odeska", level="oblast")
    ocity = await make_place(db, "Odesa", parent=odesa)
    corps = await make_group(db, kind="corps")
    brigade_a = await make_group(db, parent_id=corps.id, kind="brigade")
    brigade_b = await make_group(db, parent_id=corps.id, kind="brigade")
    a1, a2 = await make_post(db, group_id=brigade_a.id), await make_post(db, group_id=brigade_a.id)
    b1, bare = await make_post(db, group_id=brigade_b.id), await make_post(db, group_id=brigade_b.id)
    for post, place in ((a1, lcity), (a2, ocity), (b1, ocity)):
        post.place_id = place.id
        db.add(post)
    await db.commit()
    return dict(ids=ids, lviv=lviv, odesa=odesa, lcity=lcity, ocity=ocity, corps=corps, brigade_a=brigade_a,
                brigade_b=brigade_b, a1=a1, a2=a2, b1=b1, bare=bare)


async def test_units_are_found_by_a_place_and_show_their_oblasts(client, db, headers):
    admin = await make_admin(db)
    s = await _scene(db)
    url = V1.path(BrigadeRoutes.ROOT)
    in_lviv = await client.get(url, params={"place_ids": [s["lviv"].id]}, headers=headers(admin))
    assert [b["id"] for b in in_lviv.json()] == [s["brigade_a"].id], in_lviv.text
    in_odesa = await client.get(url, params={"place_ids": [s["odesa"].id]}, headers=headers(admin))
    assert {b["id"] for b in in_odesa.json()} == {s["brigade_a"].id, s["brigade_b"].id}
    places = {b["id"]: b["places"] for b in (await client.get(url, headers=headers(admin))).json()}
    assert places[s["brigade_a"].id] == [{"id": s["lviv"].id, "name": "Lvivska", "post_count": 1},
                                         {"id": s["odesa"].id, "name": "Odeska", "post_count": 1}]
    assert places[s["brigade_b"].id] == [{"id": s["odesa"].id, "name": "Odeska", "post_count": 1}]
    corps = await client.get(V1.path(CorpsRoutes.ROOT), params={"place_ids": [s["lviv"].id]}, headers=headers(admin))
    assert [c["id"] for c in corps.json()] == [s["corps"].id]
    assert corps.json()[0]["places"][0]["name"] in ("Lvivska", "Odeska")
    nothing = await client.get(url, params={"place_ids": [999999]}, headers=headers(admin))
    assert nothing.status_code == 200 and nothing.json() == []


async def test_a_unit_never_shows_a_place_of_a_post_the_caller_cannot_see(client, db, headers):
    s = await _scene(db)
    viewer = await make_user(db, user_type=UserType.ADMINISTRATOR, home_group_id=s["brigade_a"].id)
    role = await make_role(db, [P.SCOPE_GROUP_VIEW, P.POST_VIEW])
    await assign(db, viewer, role, Node.post(s["a1"].id))
    await assign(db, viewer, await make_role(db, [P.SCOPE_GROUP_VIEW]), Node.group(s["corps"].id))
    url = V1.path(BrigadeRoutes.ROOT)
    by_odesa = await client.get(url, params={"place_ids": [s["odesa"].id]}, headers=headers(viewer))
    assert by_odesa.status_code == 200 and by_odesa.json() == [], by_odesa.text     # a2 and b1 are not readable
    by_lviv = await client.get(url, params={"place_ids": [s["lviv"].id]}, headers=headers(viewer))
    assert [b["id"] for b in by_lviv.json()] == [s["brigade_a"].id]
    shown = {b["id"]: b["places"] for b in (await client.get(url, headers=headers(viewer))).json()}
    assert [p["name"] for p in shown[s["brigade_a"].id]] == ["Lvivska"]
    assert shown[s["brigade_b"].id] == []


async def test_observations_and_media_follow_the_place_the_post_has_now(client, db, headers):
    admin = await make_admin(db)
    s = await _scene(db)
    sid = s["ids"]["signal_type_id"]
    o_lviv = await make_observation(db, admin, s["a1"], sid)
    o_odesa = await make_observation(db, admin, s["a2"], sid)
    await make_media(db, o_lviv, admin)
    m_odesa = await make_media(db, o_odesa, admin)
    for path in (V1.path(ObservationRoutes.LIST_ALL), V1.path(SearchRoutes.OBSERVATIONS)):
        got = await client.get(path, params={"place_ids": [s["lviv"].id]}, headers=headers(admin))
        assert got.status_code == 200, got.text
        rows = got.json() if isinstance(got.json(), list) else got.json()["items"]
        assert [r["id"] for r in rows] == [o_lviv.id]
    for path in (V1.path(MediaRoutes.ROOT), V1.path(SearchRoutes.MEDIA)):
        got = await client.get(path, params={"place_ids": [s["odesa"].id]}, headers=headers(admin))
        assert got.status_code == 200, got.text
        rows = got.json() if isinstance(got.json(), list) else got.json()["items"]
        assert [r["id"] for r in rows] == [m_odesa.id]
    # the post's place moves: the filter follows the current place
    post = (await db.exec(select(Post).where(col(Post.id) == s["a1"].id))).one()
    post.place_id = s["ocity"].id
    db.add(post)
    await db.commit()
    got = await client.get(V1.path(ObservationRoutes.LIST_ALL), params={"place_ids": [s["lviv"].id]}, headers=headers(admin))
    assert got.json() == [] or got.json().get("items") == []
    unknown = await client.get(V1.path(ObservationRoutes.LIST_ALL), params={"place_ids": [999999]}, headers=headers(admin))
    assert unknown.status_code == 200


async def test_statistics_by_place_equal_the_per_post_sums_and_keep_the_scope(client, db, headers):
    admin = await make_admin(db)
    s = await _scene(db)
    sid = s["ids"]["signal_type_id"]
    for post, n in ((s["a1"], 1), (s["a2"], 2), (s["b1"], 3), (s["bare"], 4)):
        for _ in range(n):
            await make_observation(db, admin, post, sid)
    url = V1.path(StatisticsRoutes.ROOT)
    everyone = (await client.get(url, headers=headers(admin))).json()
    odesa = (await client.get(url, params={"place_ids": [s["odesa"].id]}, headers=headers(admin))).json()
    assert odesa["observations"]["total_in_period"] == 2 + 3
    assert {row["post_id"]: row["count"] for row in odesa["observations"]["by_post"]} == {s["a2"].id: 2, s["b1"].id: 3}
    assert odesa["posts"]["total"] == 2 and sorted(odesa["post_ids"]) == sorted([s["a2"].id, s["b1"].id])
    both = (await client.get(url, params={"place_ids": [s["odesa"].id, s["lviv"].id]}, headers=headers(admin))).json()
    assert both["observations"]["total_in_period"] == 6 and everyone["observations"]["total_in_period"] == 10
    nothing = (await client.get(url, params={"place_ids": [999999]}, headers=headers(admin))).json()
    assert nothing["observations"]["total_in_period"] == 0 and nothing["posts"]["total"] == 0

    # an operator-like reader sees only its own scope, whatever the places say
    reader = await make_user(db, user_type=UserType.ADMINISTRATOR, home_group_id=s["brigade_b"].id)
    await assign(db, reader, await make_role(db, [P.STATISTICS_VIEW]), Node.post(s["b1"].id))
    scoped = (await client.get(url, params={"place_ids": [s["odesa"].id]}, headers=headers(reader))).json()
    assert scoped["post_ids"] == [s["b1"].id] and scoped["observations"]["total_in_period"] == 3


async def test_the_export_has_the_place_columns_and_honours_place_ids(client, db, headers):
    admin = await make_admin(db)
    s = await _scene(db)
    sid = s["ids"]["signal_type_id"]
    await make_observation(db, admin, s["a1"], sid)
    await make_observation(db, admin, s["a2"], sid)
    response = await client.post(V1.path(ObservationRoutes.REPORT),
                                 json={"report_type": "all_fields", "place_ids": [s["lviv"].id]}, headers=headers(admin))
    assert response.status_code == 200, response.text
    sheet = openpyxl.load_workbook(io.BytesIO(response.content)).active
    rows = [[cell for cell in row] for row in sheet.iter_rows(values_only=True)]
    header = next(row for row in rows if row and "Пост" in row)
    for name in ("Область", "Район", "Громада", "Населений пункт"):
        assert name in header
    data = [row for row in rows[rows.index(header) + 1:] if row and row[0]]
    assert len(data) == 1
    first = header.index("Область")
    assert [cell or "" for cell in data[0][first:first + 4]] == ["Lvivska", "", "Lvivska hromada", "Lviv"]
    assert any(row and row[0] == "Місця:" and "Lvivska" in str(row[1]) for row in rows)
