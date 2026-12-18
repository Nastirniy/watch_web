"""GET /auth/workspaces: the openable children of a node, names from the database, paging, the one 403"""
import pytest
from sqlalchemy import event as sa_event

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.config import settings
from app.backend.enums.general import Permissions, UserType
from app.backend.enums.routes import AuthRoutes
from tests.helpers import give, make_group, make_post, make_user

URL = V1.path(AuthRoutes.WORKSPACES)
VIEWS = [Permissions.POST_VIEW, Permissions.SCOPE_GROUP_VIEW]


async def _admin(db, node=ROOT, **home):
    user = await make_user(db, user_type=UserType.ADMINISTRATOR, **home)
    await give(db, user, VIEWS, node)
    return user


async def _keys(client, h, **params):
    response = await client.get(URL, params=params, headers=h)
    assert response.status_code == 200, response.text
    return [item["key"] for item in response.json()["items"]], response.json()


async def test_corps_parent_lists_its_brigades_and_direct_posts(client, db, headers):
    corps = await make_group(db, "Corps A", kind="corps")
    brigade = await make_group(db, "Brigade B", parent_id=corps.id, kind="brigade")
    other = await make_group(db, "Brigade C", parent_id=corps.id, kind="brigade")
    direct = await make_post(db, "Direct post", group_id=corps.id)
    deep = await make_post(db, "Deep post", group_id=brigade.id)
    foreign = await make_group(db, "Other corps", kind="corps")
    h = headers(await _admin(db, Node.group(corps.id)))
    keys, body = await _keys(client, h, parent=f"g:{corps.id}")
    assert keys == [f"g:{brigade.id}", f"g:{other.id}", f"p:{direct.id}"]
    assert body["count_total"] == 3 and body["switcher"] is True
    by_key = {item["key"]: item for item in body["items"]}
    assert by_key[f"g:{brigade.id}"]["group_kind"] == "brigade" and by_key[f"g:{brigade.id}"]["has_children"] is True
    assert by_key[f"p:{direct.id}"]["group_kind"] is None and by_key[f"p:{direct.id}"]["code"].startswith("P")
    assert sorted(VIEWS, key=lambda p: p.value)[0].value in by_key[f"p:{direct.id}"]["permissions"]
    assert (await _keys(client, h))[0] == [f"g:{corps.id}"]
    assert (await _keys(client, h, parent=f"g:{brigade.id}"))[0] == [f"p:{deep.id}"]
    assert foreign.id and (await _keys(client, h, kind="post", parent=f"g:{corps.id}"))[0] == [f"p:{direct.id}"]


async def test_q_filters_by_name_and_order_is_by_name(client, db, headers):
    await make_post(db, "Zulu watch")
    await make_post(db, "alpha watch")
    await make_post(db, "Mike tower")
    h = headers(await _admin(db))
    assert [k for k in (await _keys(client, h))[0]]  # three posts
    _, body = await _keys(client, h, q="WATCH")
    assert [item["name"] for item in body["items"]] == ["alpha watch", "Zulu watch"] and body["count_total"] == 2
    _, body = await _keys(client, h, sort_order="descending")
    assert [item["name"] for item in body["items"]] == ["Zulu watch", "Mike tower", "alpha watch"]


async def test_the_root_administrators_first_page_holds_200_and_count_total_is_right(client, db, headers):
    for _ in range(205):
        db.add(__import__("app.backend.models.post", fromlist=["Post"]).Post(name="n", code=f"X{_:05d}"))
    await db.commit()
    h = headers(await _admin(db))
    keys, body = await _keys(client, h, page_size=200)
    assert len(keys) == 200 and body["count_total"] == 205 and body["page_size"] == 200
    assert len((await _keys(client, h, page_size=200, page=2))[0]) == 5
    assert (await client.get(URL, params={"page_size": 201}, headers=h)).status_code == 422


async def test_is_home_marks_the_home_post_and_the_home_group(client, db, headers):
    group = await make_group(db, "G")
    post = await make_post(db, "P", group_id=group.id)
    at_post = await make_user(db, user_type=UserType.ADMINISTRATOR, post_id=post.id)
    await give(db, at_post, VIEWS, ROOT)
    _, body = await _keys(client, headers(at_post), parent=f"g:{group.id}")
    assert {item["key"]: item["is_home"] for item in body["items"]} == {f"p:{post.id}": True}
    at_group = await make_user(db, user_type=UserType.ADMINISTRATOR, home_group_id=group.id)
    await give(db, at_group, VIEWS, ROOT)
    _, body = await _keys(client, headers(at_group))
    assert {item["key"]: item["is_home"] for item in body["items"]}[f"g:{group.id}"] is True


async def test_the_page_costs_a_constant_number_of_queries(client, db, headers, engine, monkeypatch):
    # every request reads the scope tree (no cache, auth/tree/cache.py): both counts hold the same work
    monkeypatch.setattr(settings.security, "scope_tree_cache_seconds", 0)
    h = headers(await _admin(db))
    statements = []

    def count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    for _ in range(3):
        await make_post(db)
        await make_group(db)
    await client.get(URL, headers=h)
    sa_event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        statements.clear()
        await client.get(URL, headers=h)
        small = len(statements)
        for _ in range(20):
            await make_post(db)
            await make_group(db)
        statements.clear()
        await client.get(URL, headers=h)
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert len(statements) == small
    names = [s for s in statements if ("FROM posts" in s or "FROM scope_groups" in s) and ".id IN (" in s]
    assert len(names) == 2


async def test_an_unopenable_parent_answers_one_body(client, db, headers):
    mine = await make_group(db, "Mine")
    foreign = await make_group(db, "Foreign")
    foreign_post = await make_post(db, "Foreign post", group_id=foreign.id)
    archived_post = await make_post(db, "Archived", group_id=mine.id)
    archived_group = await make_group(db, "Old", parent_id=mine.id)
    archived_post.is_deleted = True
    db.add(archived_post)
    group_row = await db.get(type(archived_group), archived_group.id)
    group_row.is_deleted = True
    db.add(group_row)
    await db.commit()
    unknown = ["p:999999", "g:999999", "p:99999999999999999999999999"]
    cases = {
        # the caller holds the views at one group: the foreign unit, the archived ones and the unknown ids are refused
        "scoped": (await _admin(db, Node.group(mine.id)),
                   [f"g:{foreign.id}", f"p:{foreign_post.id}", f"p:{archived_post.id}", f"g:{archived_group.id}", *unknown]),
        # a grant at the root opens the foreign unit, but never an archived one (no archive permission) or an unknown id
        "root": (await _admin(db, ROOT), [f"p:{archived_post.id}", f"g:{archived_group.id}", *unknown]),
    }
    for name, (user, parents) in cases.items():
        h = headers(user)
        bodies = []
        for parent in parents:
            response = await client.get(URL, params={"parent": parent}, headers=h)
            assert response.status_code == 403, (name, parent, response.text)
            bodies.append(response.json())
        assert all(body == bodies[0] for body in bodies), name
        text = str(bodies[0])
        for needle in (str(foreign.id), "Foreign", "Archived", "999999", "Mine"):
            assert needle not in text, needle
        assert bodies[0]["code"] == "workspace_access_denied"
        assert bodies[0]["missing"] == ["post.view", "scope_group.view"]
    assert (await _bodies_equal(client, headers, cases))


async def _bodies_equal(client, headers, cases) -> bool:
    """The body of the scoped caller and of the root administrator are the same too"""
    seen = []
    for user, parents in cases.values():
        seen.append((await client.get(URL, params={"parent": parents[-1]}, headers=headers(user))).json())
    return seen[0] == seen[1]


@pytest.mark.parametrize("parent", ["p:0", "g:-1", "p:007", "x:1", "g:", ""])
async def test_a_malformed_parent_is_422(client, db, headers, parent):
    response = await client.get(URL, params={"parent": parent}, headers=headers(await _admin(db)))
    assert response.status_code == 422, response.text
    (error,) = response.json()["errors"]
    assert error["code"] == "workspace_invalid" and error["parameter"] == "parent" and error["location"] == "query"


async def test_a_user_without_rights_gets_an_empty_page_and_no_switcher(client, db, headers):
    await make_post(db)
    keys, body = await _keys(client, headers(await make_user(db)))
    assert keys == [] and body["count_total"] == 0 and body["switcher"] is False


async def test_every_descending_sort_order_reverses_the_list(client, db, headers):
    for name in ("Alpha", "Bravo", "Charlie"):
        await make_post(db, name)
    h = headers(await _admin(db))
    for order in ("descending", "descending_nulls_first", "descending_nulls_last"):
        _, body = await _keys(client, h, sort_order=order)
        assert [item["name"] for item in body["items"]] == ["Charlie", "Bravo", "Alpha"], order
    _, body = await _keys(client, h, sort_order="ascending_nulls_last")
    assert [item["name"] for item in body["items"]] == ["Alpha", "Bravo", "Charlie"]


async def test_parent_root_is_the_top_for_everyone(client, db, headers):
    corps = await make_group(db, "Corps", kind="corps")
    await make_post(db, "Direct", group_id=corps.id)
    scoped = headers(await _admin(db, Node.group(corps.id)))
    top = (await _keys(client, scoped))[1]
    assert (await _keys(client, scoped, parent="root"))[1] == top
    root = headers(await _admin(db))
    assert (await _keys(client, root, parent="root"))[1] == (await _keys(client, root))[1]


async def test_permissions_of_an_item_are_tree_permissions_only(client, db, headers):
    post = await make_post(db, "P")
    user = await _admin(db)
    await give(db, user, [Permissions.AUDIT_VIEW], ROOT)
    _, body = await _keys(client, headers(user))
    item = next(row for row in body["items"] if row["key"] == f"p:{post.id}")
    assert Permissions.POST_VIEW.value in item["permissions"] and Permissions.AUDIT_VIEW.value not in item["permissions"]
