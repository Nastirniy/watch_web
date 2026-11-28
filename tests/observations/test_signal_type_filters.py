"""Filters of the signal type list and search (GET /signal-types/list-all, GET /search/signal-types): category_ids
(any of; a column value: only narrows, never 403; the single category_id is not a filter: 422 extra_forbidden)."""
import pytest

from app.backend.api.v1 import V1
from app.backend.enums.routes import SearchRoutes, SignalTypeRoutes
from tests.helpers import make_dictionary, make_user


def _url(search: bool) -> str:
    return V1.path(SearchRoutes.SIGNAL_TYPES if search else SignalTypeRoutes.LIST_ALL)


def _ids(response, search: bool) -> set:
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["items"] if search else body
    return {item["id"] for item in items}


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_category_ids_any_of(client, db, headers, search):
    made = [await make_dictionary(db) for _ in range(3)]
    h = headers(await make_user(db, perms=["signal_type.view"]))
    first, second, _ = made
    asked = {"category_ids": [first["category_id"], second["category_id"]], "page_size": 200}
    assert _ids(await client.get(_url(search), params=asked, headers=h), search) == {
        first["signal_type_id"], second["signal_type_id"]}
    asked = {"category_ids": [first["category_id"], 987654, 0, -1], "page_size": 200}
    assert _ids(await client.get(_url(search), params=asked, headers=h), search) == {first["signal_type_id"]}
    asked = {"category_ids": [987654]}
    assert _ids(await client.get(_url(search), params=asked, headers=h), search) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [False, True])
async def test_category_id_single_is_not_a_filter(client, db, headers, search):
    made = await make_dictionary(db)
    h = headers(await make_user(db, perms=["signal_type.view"]))
    response = await client.get(_url(search), params={"category_id": made["category_id"]}, headers=h)
    assert response.status_code == 422, response.text
    items = response.json()["errors"]
    assert [(item["code"], item["parameter"]) for item in items] == [("extra_forbidden", "category_id")]
