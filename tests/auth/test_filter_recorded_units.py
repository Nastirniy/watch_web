"""The owner rule of unit filters with placement=recorded: a unit the current tree does not let the caller name is
still within when it is recorded on an observation the list could show (an observation of a post where the list's
permissions are in effect). A post that left a brigade keeps its old observations findable by that brigade; current
placement and a brigade never recorded on visible posts follow the current tree (dropped, alone 403)."""
import io

import openpyxl
import pytest
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import Node
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import MediaRoutes, ObservationRoutes, PostRoutes, SearchRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.services.scope import units as units_service
from tests.helpers import (
    assign,
    make_admin,
    make_dictionary,
    make_group,
    make_media,
    make_post,
    make_role,
    make_user,
    observation_payload,
)

UNKNOWN = 987654
REPORT = V1.path(ObservationRoutes.REPORT)
COMMENT_HEADER = "Коментар"   # the comment column header of the report


async def _scene(client, db, headers, bare=()):
    """corps X > brigade X, corps Y > brigade Y, corps Z > brigade Z. Post p sits in brigade X: o1 is created there,
    then p moves to brigade Y and o2 is created. Post q (brigade Z, foreign to the caller) has o3. Each observation
    has one image, but those named in bare ("o1", ...). The caller holds observation.view, media.view and
    export.create at p only."""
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
    named = {"o1": o1, "o2": o2, "o3": o3}
    media = {o: (await make_media(db, rows[o], admin)).id for key, o in named.items() if key not in bare}
    caller = await make_user(db, user_type=UserType.ANALYST)
    await assign(db, caller, await make_role(db, [P.OBSERVATION_VIEW, P.MEDIA_VIEW, P.EXPORT_CREATE]), Node.post(p.id))
    return dict(caller=caller, corps=corps, brigade=brigade, p=p, q=q, o1=o1, o2=o2, o3=o3, media=media)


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


async def test_report_names_a_recorded_unit_of_the_callers_history(client, db, headers):
    """A brigade kept through the caller's history (placement=recorded) is named in the filter rows of a preset as
    any kept unit is, "name (#id)"; with placement=current the same filter is refused"""
    s = await _scene(client, db, headers)
    h = headers(s["caller"])
    x = s["brigade"]["X"]
    body = {"report_type": "rc_freq_part", "brigade_ids": [x.id]}
    response = await client.post(REPORT, json={**body, "placement": "recorded"}, headers=h)
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
    block = {row[0]: row[1] for row in rows if row and row[0]}
    assert block["Бригади:"] == f"Brigade X (#{x.id})"
    _refused(await client.post(REPORT, json={**body, "placement": "current"}, headers=h), "brigade_ids")


async def test_archived_observation_counts_only_where_the_list_shows_it(client, db, headers):
    """An observation the list cannot show (archived, without include_deleted) does not make its unit within"""
    s = await _scene(client, db, headers)
    row = (await db.exec(select(Observation).where(col(Observation.id) == s["o1"]))).one()
    row.is_deleted = True
    db.add(row)
    await db.commit()
    h = headers(s["caller"])
    url = V1.path(ObservationRoutes.LIST_ALL)
    _refused(await client.get(url, params={"brigade_ids": [s["brigade"]["X"].id]}, headers=h), "brigade_ids")


async def _archive(db, model, row_id) -> None:
    row = (await db.exec(select(model).where(col(model.id) == row_id))).one()
    row.is_deleted = True
    db.add(row)
    await db.commit()


async def _caller(db, permissions, *nodes, user_type=UserType.ANALYST):
    """A user holding one role of these permissions at each node"""
    user = await make_user(db, user_type=user_type)
    role = await make_role(db, permissions)
    for node in nodes:
        await assign(db, user, role, node)
    return user


async def test_report_needs_both_permissions_at_the_same_post(client, db, headers):
    """observation.view at p and export.create only at q: no post carries both, so brigade X is not within"""
    s = await _scene(client, db, headers)
    caller = await _caller(db, [P.OBSERVATION_VIEW], Node.post(s["p"].id))
    await assign(db, caller, await make_role(db, [P.EXPORT_CREATE]), Node.post(s["q"].id))
    h = headers(caller)
    _refused(await client.post(REPORT, json={"report_type": "all_fields", "brigade_ids": [s["brigade"]["X"].id]},
                               headers=h), "brigade_ids")


async def test_archived_observation_counts_where_the_list_shows_archived_rows(client, db, headers):
    """include_deleted with observation.archive in effect at p: the archived o1 makes brigade X within and is listed;
    observation.archive only at q shows no archived row of p, so X stays outside"""
    s = await _scene(client, db, headers)
    await _archive(db, Observation, s["o1"])
    url = V1.path(ObservationRoutes.LIST_ALL)
    asked = {"brigade_ids": [s["brigade"]["X"].id], "include_deleted": True}
    here = await _caller(db, [P.OBSERVATION_VIEW, P.OBSERVATION_ARCHIVE], Node.post(s["p"].id),
                         user_type=UserType.ADMINISTRATOR)
    assert _ids(await client.get(url, params=asked, headers=headers(here))) == {s["o1"]}
    elsewhere = await _caller(db, [P.OBSERVATION_VIEW], Node.post(s["p"].id), user_type=UserType.ADMINISTRATOR)
    await assign(db, elsewhere, await make_role(db, [P.OBSERVATION_VIEW, P.OBSERVATION_ARCHIVE]), Node.post(s["q"].id))
    _refused(await client.get(url, params=asked, headers=headers(elsewhere)), "brigade_ids")


MEDIA_LISTS = [
    pytest.param(V1.path(MediaRoutes.ROOT), id="media"),
    pytest.param(V1.path(SearchRoutes.MEDIA), id="search-media"),
]


@pytest.mark.parametrize("url", MEDIA_LISTS)
async def test_media_lists_need_a_media_row_of_the_old_unit(client, db, headers, url):
    """A media.view caller learns a past unit of its post only from a media row it could list: o1 without media keeps
    brigade X outside (403, not an empty 200)"""
    s = await _scene(client, db, headers, bare=("o1",))
    caller = await _caller(db, [P.MEDIA_VIEW], Node.post(s["p"].id))
    asked = {"placement": "recorded", "brigade_ids": [s["brigade"]["X"].id]}
    _refused(await client.get(url, params=asked, headers=headers(caller)), "brigade_ids")


@pytest.mark.parametrize("url", MEDIA_LISTS)
async def test_media_lists_keep_an_old_unit_with_a_media_row(client, db, headers, url):
    s = await _scene(client, db, headers)
    caller = await _caller(db, [P.MEDIA_VIEW], Node.post(s["p"].id))
    asked = {"placement": "recorded", "brigade_ids": [s["brigade"]["X"].id]}
    assert _ids(await client.get(url, params=asked, headers=headers(caller))) == {s["media"][s["o1"]]}


@pytest.mark.parametrize("url", MEDIA_LISTS)
async def test_media_lists_count_archived_media_where_they_show_it(client, db, headers, url):
    """o1's only media row archived: brigade X is within with include_deleted and media.archive in effect at p,
    outside without include_deleted or with media.archive only at q"""
    s = await _scene(client, db, headers)
    await _archive(db, MediaFile, s["media"][s["o1"]])
    asked = {"placement": "recorded", "brigade_ids": [s["brigade"]["X"].id]}
    here = await _caller(db, [P.MEDIA_VIEW, P.MEDIA_ARCHIVE], Node.post(s["p"].id), user_type=UserType.ADMINISTRATOR)
    _refused(await client.get(url, params=asked, headers=headers(here)), "brigade_ids")
    assert _ids(await client.get(url, params={**asked, "include_deleted": True}, headers=headers(here))) ==         {s["media"][s["o1"]]}
    elsewhere = await _caller(db, [P.MEDIA_VIEW], Node.post(s["p"].id), user_type=UserType.ADMINISTRATOR)
    await assign(db, elsewhere, await make_role(db, [P.MEDIA_VIEW, P.MEDIA_ARCHIVE]), Node.post(s["q"].id))
    _refused(await client.get(url, params={**asked, "include_deleted": True}, headers=headers(elsewhere)),
             "brigade_ids")


@pytest.mark.parametrize("url,media", LISTS)
async def test_a_brigade_in_corps_ids_is_outside_under_recorded(client, db, headers, url, media):
    """The history accepts a unit only for the field of its kind: brigade X sent as a corps is outside"""
    s = await _scene(client, db, headers)
    _refused(await client.get(url, params={"placement": "recorded", "corps_ids": [s["brigade"]["X"].id]},
                              headers=headers(s["caller"])), "corps_ids")


async def test_report_dropped_count_leaves_out_the_ids_the_history_keeps(client, db, headers):
    """brigade X kept through the history is not dropped; brigade Z (recorded only on a foreign post) is"""
    s = await _scene(client, db, headers)
    h = headers(s["caller"])
    x, z = s["brigade"]["X"].id, s["brigade"]["Z"].id
    body = {"report_type": "all_fields", "placement": "recorded"}
    assert len(_data_rows(await client.post(REPORT, json={**body, "brigade_ids": [x]}, headers=h))) == 1
    assert len(_data_rows(await client.post(REPORT, json={**body, "brigade_ids": [x, z]}, headers=h))) == 1
    rows = (await db.exec(select(AuditLog).where(col(AuditLog.event) == AuditEvent.OBSERVATION_REPORT_EXPORT.code)
                          .order_by(AuditLog.id).execution_options(populate_existing=True))).all()
    clean, dropped = rows
    assert "dropped_count" not in clean.params
    assert clean.new_values["filters"]["brigade_ids"] == [x]
    assert dropped.params["dropped_count"] == 1
    assert dropped.new_values["filters"]["brigade_ids"] == [x]


def test_history_query_is_one_bounded_exists_per_refused_id():
    """One round trip, one EXISTS per refused id (each stops at its first qualifying row), never a DISTINCT over every
    observation_units row of the units; the media lists add the media row inside each EXISTS"""
    from sqlalchemy.dialects import mysql

    def sql(*args) -> str:
        return str(units_service.recorded_units_query(*args).compile(dialect=mysql.dialect()))

    plain = sql([5, 3, 5, 9], frozenset({1, 2}), frozenset())
    assert plain.count("UNION ALL") == 2 and plain.count("EXISTS") == 3
    assert "DISTINCT" not in plain and "media_files" not in plain
    media = sql([3, 9], frozenset({1}), frozenset(), units_service.MediaShown(frozenset({1})))
    assert media.count("UNION ALL") == 1 and media.count("EXISTS") == 4 and media.count("FROM media_files") == 2
    assert units_service.recorded_units_query([], None, None) is None
    assert units_service.recorded_units_query([3], frozenset(), None) is None
