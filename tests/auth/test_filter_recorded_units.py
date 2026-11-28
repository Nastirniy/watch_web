"""The owner rule of unit filters with placement=recorded: a unit the current tree does not let the caller name is
still within when it is recorded on an observation the list could show (an observation of a post where the list's
permissions are in effect). A post that left a brigade keeps its old observations findable by that brigade; current
placement and a brigade never recorded on visible posts follow the current tree (dropped, alone 403)."""
import io

import openpyxl
import pytest
from sqlmodel import select

from app.backend.api.v1 import V1
from app.backend.auth.scope import Node
from app.backend.enums.general import Permissions as P, UserType
from app.backend.enums.routes import MediaRoutes, ObservationRoutes, PostRoutes, SearchRoutes
from app.backend.models.observation import Observation
from app.backend.services import units as units_service
from tests.helpers import (assign, make_admin, make_dictionary, make_group, make_media, make_post, make_role, make_user,
                           observation_payload)

UNKNOWN = 987654
REPORT = V1.path(ObservationRoutes.REPORT)
COMMENT_HEADER = "Коментар"   # the comment column header of the report


async def _scene(client, db, headers):
    """corps X > brigade X, corps Y > brigade Y, corps Z > brigade Z. Post p sits in brigade X: o1 is created there,
    then p moves to brigade Y and o2 is created. Post q (brigade Z, foreign to the caller) has o3. Each observation
    has one image. The caller holds observation.view, media.view and export.create at p only."""
    admin = await make_admin(db)
    h = headers(admin)
    ids = await make_dictionary(db)
    corps = {name: await make_group(db, name=f"Corps {name}", kind="corps") for name in "XYZ"}
    brigade = {name: await make_group(db, name=f"Brigade {name}", parent_id=corps[name].id, kind="brigade")
               for name in "XYZ"}
    p = await make_post(db, name="Post P", group_id=brigade["X"].id)
    q = await make_post(db, name="Post Q", group_id=brigade["Z"].id)

    async def observe(post_id):
        r = await client.post(V1.path(ObservationRoutes.CREATE), json=observation_payload(post_id, ids["signal_type_id"]),
                              headers=h)
        assert r.status_code == 200, r.text
        return r.json()["id"]

    o1 = await observe(p.id)
    r = await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=p.id), json={"group_id": brigade["Y"].id}, headers=h)
    assert r.status_code == 200, r.text
    o2 = await observe(p.id)
    o3 = await observe(q.id)
    rows = {o.id: o for o in (await db.exec(select(Observation).where(Observation.id.in_([o1, o2, o3])))).all()}
    media = {o: (await make_media(db, rows[o], admin)).id for o in (o1, o2, o3)}
    caller = await make_user(db, user_type=UserType.ANALYST)
    await assign(db, caller, await make_role(db, [P.OBSERVATION_VIEW, P.MEDIA_VIEW, P.EXPORT_CREATE]), Node.post(p.id))
    return dict(caller=caller, corps=corps, brigade=brigade, o1=o1, o2=o2, o3=o3, media=media)


LISTS = [
    pytest.param(V1.path(ObservationRoutes.LIST_ALL), False, id="observations"),
    pytest.param(V1.path(SearchRoutes.OBSERVATIONS), False, id="search-observations"),
    pytest.param(V1.path(MediaRoutes.ROOT), True, id="media"),
    pytest.param(V1.path(SearchRoutes.MEDIA), True, id="search-media"),
]


def _ids(response) -> set:
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["items"] if isinstance(body, dict) else body
    return {item["id"] for item in items}


def _refused(response, filter_name: str) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "filter_outside_scope"
    assert response.json()["filter_name"] == filter_name


def _rows(s, media: bool, *observations) -> set:
    return {s["media"][o] if media else o for o in observations}


@pytest.mark.parametrize("url,media", LISTS)
async def test_recorded_unit_of_the_callers_history_stays(client, db, headers, url, media):
    s = await _scene(client, db, headers)
    h = headers(s["caller"])
    x, y, z = (s["brigade"][name].id for name in "XYZ")
    recorded = {"placement": "recorded"}
    assert _ids(await client.get(url, params={**recorded, "brigade_ids": [x]}, headers=h)) == _rows(s, media, s["o1"])
    assert _ids(await client.get(url, params={**recorded, "corps_ids": [s["corps"]["X"].id]}, headers=h)) == \
        _rows(s, media, s["o1"])
    assert _ids(await client.get(url, params={**recorded, "brigade_ids": [y]}, headers=h)) == _rows(s, media, s["o2"])
    # brigade Z is recorded only on q, a post outside the caller's rights: dropped, alone refused
    _refused(await client.get(url, params={**recorded, "brigade_ids": [z]}, headers=h), "brigade_ids")
    _refused(await client.get(url, params={**recorded, "corps_ids": [s["corps"]["Z"].id]}, headers=h), "corps_ids")
    mixed = await client.get(url, params={**recorded, "brigade_ids": [x, z, UNKNOWN, 0]}, headers=h)
    assert _ids(mixed) == _rows(s, media, s["o1"])


@pytest.mark.parametrize("url,media", LISTS)
async def test_current_placement_follows_the_current_tree(client, db, headers, url, media):
    s = await _scene(client, db, headers)
    h = headers(s["caller"])
    x, y = s["brigade"]["X"].id, s["brigade"]["Y"].id
    current = {"placement": "current"}
    _refused(await client.get(url, params={**current, "brigade_ids": [x]}, headers=h), "brigade_ids")
    assert _ids(await client.get(url, params={**current, "brigade_ids": [x, y]}, headers=h)) == \
        _rows(s, media, s["o1"], s["o2"])


async def test_no_history_query_unless_recorded_and_refused(client, db, headers, monkeypatch):
    """The history query runs only for placement=recorded and only for the ids the current tree refuses"""
    s = await _scene(client, db, headers)
    h = headers(s["caller"])
    calls = []
    original = units_service.recorded_units_within

    async def spy(session, unit_ids, *args, **kwargs):
        calls.append(sorted(unit_ids))
        return await original(session, unit_ids, *args, **kwargs)

    monkeypatch.setattr(units_service, "recorded_units_within", spy)
    url = V1.path(ObservationRoutes.LIST_ALL)
    x, y = s["brigade"]["X"].id, s["brigade"]["Y"].id
    _refused(await client.get(url, params={"placement": "current", "brigade_ids": [x]}, headers=h), "brigade_ids")
    assert _ids(await client.get(url, params={"placement": "recorded", "brigade_ids": [y]}, headers=h)) == {s["o2"]}
    assert calls == []
    assert _ids(await client.get(url, params={"placement": "recorded", "brigade_ids": [x, y]}, headers=h)) == \
        {s["o1"], s["o2"]}
    assert calls == [[x]]


def _data_rows(response) -> list:
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
    header = next(i for i, row in enumerate(rows) if row and COMMENT_HEADER in row)
    return rows[header + 1:]


async def test_report_recorded_unit_of_the_callers_history(client, db, headers):
    s = await _scene(client, db, headers)
    h = headers(s["caller"])
    x, z = s["brigade"]["X"].id, s["brigade"]["Z"].id
    body = {"report_type": "all_fields"}
    assert len(_data_rows(await client.post(REPORT, json={**body, "brigade_ids": [x]}, headers=h))) == 1
    _refused(await client.post(REPORT, json={**body, "placement": "current", "brigade_ids": [x]}, headers=h),
             "brigade_ids")
    _refused(await client.post(REPORT, json={**body, "brigade_ids": [z]}, headers=h), "brigade_ids")


async def test_archived_observation_counts_only_where_the_list_shows_it(client, db, headers):
    """An observation the list cannot show (archived, without include_deleted) does not make its unit within"""
    s = await _scene(client, db, headers)
    row = (await db.exec(select(Observation).where(Observation.id == s["o1"]))).one()
    row.is_deleted = True
    db.add(row)
    await db.commit()
    h = headers(s["caller"])
    url = V1.path(ObservationRoutes.LIST_ALL)
    _refused(await client.get(url, params={"brigade_ids": [s["brigade"]["X"].id]}, headers=h), "brigade_ids")
