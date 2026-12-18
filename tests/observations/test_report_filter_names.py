"""The names the report's filter block may print: the HTTP rules (a name only where the caller may learn it, else
#<id>) and printable_filter_names called directly"""
from datetime import datetime, timezone

from app.backend.api.v1 import V1
from app.backend.auth import report_filter_names
from app.backend.auth.context import AuthContext, load_auth_context
from app.backend.auth.report_filter_names import printable_filter_names
from app.backend.auth.scope import ROOT, Node
from app.backend.enums.general import ObservationReportType, Permissions, UserType
from app.backend.enums.routes import ObservationRoutes
from app.backend.filters.observation_report_filter import ObservationReportCriteria, ObservationReportFilter
from app.backend.models.observation import Observation
from tests.helpers import make_admin, make_dictionary, make_group, make_observation, make_place, make_post, make_user
from tests.observations.helpers import attach_tag, make_report_reader, report_filter_block

REPORT = V1.path(ObservationRoutes.REPORT)


async def _set(db, observation, **values):
    row = await db.get(Observation, observation.id)
    for name, value in values.items():
        setattr(row, name, value)
    db.add(row)
    await db.commit()


async def _block(client, headers, caller, **filters):
    response = await client.post(REPORT, json={"report_type": "all_fields", **filters}, headers=headers(caller))
    return report_filter_block(response)


async def test_report_names_user_named_only_as_disappeared_by_of_a_row(client, db, headers):
    ids = await make_dictionary(db)
    mine = await make_post(db)
    elsewhere = await make_post(db)
    reader = await make_report_reader(db, Node.post(mine.id))
    marker = await make_user(db, post_id=elsewhere.id)          # not covered by user.view
    author = await make_user(db, post_id=elsewhere.id)
    observation = await make_observation(db, author, mine, ids["signal_type_id"])

    assert (await _block(client, headers, reader, disappeared_by_ids=[marker.id]))["Зникнення зафіксував:"] == (
        f"#{marker.id}"), "not on a row yet"
    await _set(db, observation, disappeared_at=datetime.now(timezone.utc), disappeared_by=marker.id)
    named = await _block(client, headers, reader, disappeared_by_ids=[marker.id])
    assert named["Зникнення зафіксував:"] == f"{marker.username_alias} (#{marker.id})"


async def test_report_names_user_homed_at_a_group(client, db, headers):
    group = await make_group(db)
    below = await make_post(db, group_id=group.id)
    homed = await make_user(db, home_group_id=group.id)

    at_group = await make_report_reader(db, ROOT, (Permissions.USER_VIEW, Node.group(group.id)),
                                        user_type=UserType.ADMINISTRATOR)
    assert (await _block(client, headers, at_group, user_ids=[homed.id]))["Користувачі:"] == (
        f"{homed.username_alias} (#{homed.id})")
    # user.view held only below the group covers no user homed at the group
    at_post = await make_report_reader(db, ROOT, (Permissions.USER_VIEW, Node.post(below.id)),
                                       user_type=UserType.ADMINISTRATOR)
    assert (await _block(client, headers, at_post, user_ids=[homed.id]))["Користувачі:"] == f"#{homed.id}"


async def test_report_names_user_without_home(client, db, headers):
    post = await make_post(db)
    homeless = await make_user(db)
    at_post = await make_report_reader(db, ROOT, (Permissions.USER_VIEW, Node.post(post.id)),
                                       user_type=UserType.ADMINISTRATOR)
    assert (await _block(client, headers, at_post, user_ids=[homeless.id]))["Користувачі:"] == f"#{homeless.id}"
    at_root = await make_report_reader(db, ROOT, (Permissions.USER_VIEW, ROOT), user_type=UserType.ADMINISTRATOR)
    assert (await _block(client, headers, at_root, user_ids=[homeless.id]))["Користувачі:"] == (
        f"{homeless.username_alias} (#{homeless.id})")


async def test_report_names_signal_type_on_no_row(client, db, headers):
    ids = await make_dictionary(db)
    other_post = await make_post(db)
    plain = await make_report_reader(db, Node.post((await make_post(db)).id))
    assert (await _block(client, headers, plain, signal_type_ids=[ids["signal_type_id"]]))["Типи сигналів:"] == (
        f"#{ids['signal_type_id']}")
    # signal_type.view held anywhere, even at a post the report does not cover
    viewer = await make_report_reader(db, Node.post((await make_post(db)).id),
                                      (Permissions.SIGNAL_TYPE_VIEW, Node.post(other_post.id)),
                                      user_type=UserType.ADMINISTRATOR)
    named = (await _block(client, headers, viewer, signal_type_ids=[ids["signal_type_id"]]))["Типи сигналів:"]
    assert named.endswith(f"(#{ids['signal_type_id']})") and not named.startswith("#")


async def test_report_names_place_ids(client, db, headers):
    admin = await make_admin(db)
    place = await make_place(db, name="Place of the report")
    block = await _block(client, headers, admin, place_ids=[place.id, 999999])
    assert block["Місця:"] == f"Place of the report (#{place.id}), #999999"


async def _context(db, user) -> AuthContext:
    return await load_auth_context(db, user)


async def test_printable_filter_names_tag_lookup_spans_batches(db, monkeypatch):
    ids = await make_dictionary(db)
    post = await make_post(db)
    reader = await make_report_reader(db, Node.post(post.id))           # no tag.view
    await make_observation(db, reader, post, ids["signal_type_id"])
    await make_observation(db, reader, post, ids["signal_type_id"])
    monkeypatch.setattr(report_filter_names, "_TAG_READ_BATCH", 1)
    rows = await ObservationReportFilter.load_rows(
        db, ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS), None, None, limit=10,
        unit_condition=None)
    assert len(rows) == 2
    last = rows[-1].observation_id                     # the tag is on the second batch's observation only
    await attach_tag(db, await db.get(Observation, last), ids["tag_id"])
    criteria = ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS, tag_ids=[ids["tag_id"]])
    names = await printable_filter_names(db, await _context(db, reader), criteria, rows)
    assert list(names["tags"]) == [ids["tag_id"]]


async def test_printable_filter_names_returns_dicts_by_kind(db):
    ids = await make_dictionary(db)
    post = await make_post(db, name="Named post")
    admin = await make_admin(db)
    criteria = ObservationReportCriteria(
        report_type=ObservationReportType.ALL_FIELDS, post_ids=[post.id], signal_type_ids=[ids["signal_type_id"]],
        tag_ids=[ids["tag_id"]], user_ids=[admin.id])
    names = await printable_filter_names(db, await _context(db, admin), criteria, [])
    assert names["posts"] == {post.id: "Named post"}
    assert set(names["signal_types"]) == {ids["signal_type_id"]} and set(names["tags"]) == {ids["tag_id"]}
    assert names["users"] == {admin.id: admin.username_alias or admin.username}
    assert "places" not in names


async def test_printable_filter_names_leaves_unreadable_ids_out(db):
    ids = await make_dictionary(db)
    post = await make_post(db)
    reader = await make_report_reader(db, Node.post(post.id))
    stranger = await make_user(db)
    criteria = ObservationReportCriteria(
        report_type=ObservationReportType.ALL_FIELDS, signal_type_ids=[ids["signal_type_id"]],
        tag_ids=[ids["tag_id"]], user_ids=[stranger.id, reader.id])
    names = await printable_filter_names(db, await _context(db, reader), criteria, [])
    assert "signal_types" not in names and "tags" not in names
    assert names["users"] == {reader.id: reader.username_alias or reader.username}
