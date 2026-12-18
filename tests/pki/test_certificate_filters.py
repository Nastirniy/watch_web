"""Filters of the certificate list across users (GET /certificates/): user_ids (owners, any of; a column-value filter),
post_ids, corps_ids, brigade_ids (the owner's home post now, any of each; every field given holding), label_contains
(the certificate label grammar), serial (either form: nginx's '0A1B' and the stored 'a1b'), revoked_from / to
(inclusive). The singles user_id and post_id are not filters any more (422 extra_forbidden). The scope fields follow
the owner rule of scope filters (2026-11-28) with the rights the list reads its rows by, certificate.view and user.view:
a post where both are in effect, a group the caller may be told of with both, stays; the others are dropped; a field
with none of them, unknown ids alike, answers 403 filter_outside_scope with one body."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import mysql

from app.backend.api.v1 import V1
from app.backend.auth.context import UserScope
from app.backend.auth.session.certificates import hash_data, serial_forms, serial_hashes
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.enums.general import Permissions as P
from app.backend.enums.general import UserType
from app.backend.enums.routes import CertificateRoutes
from app.backend.filters.certificate_filter import CertificateCriteria, CertificateFilterService
from app.backend.models.user_certificate import UserCertificate
from app.backend.pki.profile import LABEL_MAX_LENGTH
from tests.helpers import assign, make_admin, make_certificate_row, make_group, make_post, make_role, make_user

ALL_CERTIFICATES = V1.path(CertificateRoutes.ROOT)
UNKNOWN = 987654


async def _listed(client, h, **params) -> set:
    response = await client.get(ALL_CERTIFICATES, params={"page_size": 200, **params}, headers=h)
    assert response.status_code == 200, response.text
    return {record["id"] for record in response.json()}


def _refused(response, filter_name: str) -> dict:
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["code"] == "filter_outside_scope" and body["filter_name"] == filter_name, body
    return body


def _field_error(response, parameter: str) -> str:
    assert response.status_code == 422, response.text
    (error,) = response.json()["errors"]
    assert error["parameter"] == parameter, error
    return error["code"]


async def _scene(db):
    """corps C > brigade B > posts p1, p2; corps C > post p0; corps D > brigade E > post p5; post p4 at the root.
    One user at home at each post with one certificate (certs[name])."""
    corps = await make_group(db, name="Corps C", kind="corps")
    brigade = await make_group(db, name="Brigade B", parent_id=corps.id, kind="brigade")
    corps_d = await make_group(db, name="Corps D", kind="corps")
    brigade_e = await make_group(db, name="Brigade E", parent_id=corps_d.id, kind="brigade")
    posts = dict(p0=await make_post(db, group_id=corps.id), p1=await make_post(db, group_id=brigade.id),
                 p2=await make_post(db, group_id=brigade.id), p4=await make_post(db),
                 p5=await make_post(db, group_id=brigade_e.id))
    users, certs = {}, {}
    for name, post in posts.items():
        users[name] = await make_user(db, post_id=post.id)
        certs[name] = (await make_certificate_row(db, users[name])).id
    return dict(C=corps, B=brigade, D=corps_d, E=brigade_e, users=users, certs=certs, **posts)


def _c(s, *names) -> set:
    return {s["certs"][name] for name in names}


async def _limited(db, s):
    """certificate.view and user.view at brigade B only: posts p1, p2; B and C on its path"""
    caller = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, caller, await make_role(db, [P.CERTIFICATE_VIEW, P.USER_VIEW]), Node.group(s["B"].id))
    return caller


# ----------------------------------------------------------------- each field, any of
async def test_post_ids_any_of(client, db, headers):
    s = await _scene(db)
    h = headers(await make_admin(db))
    assert await _listed(client, h, post_ids=[s["p1"].id]) == _c(s, "p1")
    assert await _listed(client, h, post_ids=[s["p1"].id, s["p5"].id]) == _c(s, "p1", "p5")


async def test_corps_ids_any_of(client, db, headers):
    s = await _scene(db)
    h = headers(await make_admin(db))
    assert await _listed(client, h, corps_ids=[s["C"].id]) == _c(s, "p0", "p1", "p2")
    assert await _listed(client, h, corps_ids=[s["C"].id, s["D"].id]) == _c(s, "p0", "p1", "p2", "p5")
    assert await _listed(client, h, corps_ids=[s["B"].id]) == set()  # a brigade is no corps


async def test_brigade_ids_any_of(client, db, headers):
    s = await _scene(db)
    h = headers(await make_admin(db))
    assert await _listed(client, h, brigade_ids=[s["B"].id]) == _c(s, "p1", "p2")
    assert await _listed(client, h, brigade_ids=[s["B"].id, s["E"].id]) == _c(s, "p1", "p2", "p5")
    assert await _listed(client, h, brigade_ids=[s["C"].id]) == set()  # a corps is no brigade


async def test_every_field_given_holds(client, db, headers):
    s = await _scene(db)
    h = headers(await make_admin(db))
    assert await _listed(client, h, corps_ids=[s["C"].id], brigade_ids=[s["B"].id, s["E"].id]) == _c(s, "p1", "p2")
    assert await _listed(client, h, corps_ids=[s["C"].id], post_ids=[s["p0"].id, s["p5"].id]) == _c(s, "p0")
    assert await _listed(client, h, brigade_ids=[s["B"].id], post_ids=[s["p0"].id]) == set()


async def test_user_ids_any_of_only_narrow(client, db, headers):
    """user_ids is a column-value filter: a user outside the caller's rights gives nothing, never 403"""
    s = await _scene(db)
    users = s["users"]
    admin = headers(await make_admin(db))
    assert await _listed(client, admin, user_ids=[users["p1"].id, users["p5"].id]) == _c(s, "p1", "p5")
    limited = headers(await _limited(db, s))
    assert await _listed(client, limited, user_ids=[users["p1"].id, users["p5"].id]) == _c(s, "p1")
    assert await _listed(client, limited, user_ids=[users["p5"].id, UNKNOWN]) == set()


@pytest.mark.parametrize("name", ["post_id", "user_id", "corps_id", "brigade_id"])
async def test_a_single_is_not_a_filter(client, db, headers, name):
    """The singles were replaced by the plurals: like any parameter the list does not know, 422 extra_forbidden"""
    h = headers(await make_admin(db))
    assert _field_error(await client.get(ALL_CERTIFICATES, params={name: 1}, headers=h), name) == "extra_forbidden"


# ----------------------------------------------------------------- the scope rule
@pytest.mark.parametrize("field,own,foreign", [
    ("post_ids", ["p1"], ["p5", "p0", "p4"]),
    ("corps_ids", ["C"], ["D"]),
    ("brigade_ids", ["B"], ["E"]),
])
async def test_ids_outside_the_rights_are_dropped(client, db, headers, field, own, foreign):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    allowed = await _listed(client, h, **{field: [s[name].id for name in own]})
    assert allowed == (_c(s, "p1") if field == "post_ids" else _c(s, "p1", "p2"))
    mixed = await _listed(client, h, **{field: [*(s[name].id for name in own), *(s[name].id for name in foreign),
                                                UNKNOWN, 0, -3]})
    assert mixed == allowed


@pytest.mark.parametrize("field,foreign", [("post_ids", ["p5", "p0"]), ("corps_ids", ["D"]), ("brigade_ids", ["E"])])
async def test_a_field_wholly_outside_is_refused_with_one_body(client, db, headers, field, foreign):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    asked = [[s[name].id for name in foreign], [UNKNOWN], [0], [-1], [s[foreign[0]].id, UNKNOWN]]
    bodies = [_refused(await client.get(ALL_CERTIFICATES, params={field: ids}, headers=h), field) for ids in asked]
    assert all(body == bodies[0] for body in bodies), bodies
    assert bodies[0]["missing"] == ["certificate.view", "user.view"]


async def test_both_rights_are_needed_at_the_post(client, db, headers):
    """certificate.view at p5 without user.view there: p5 is outside (the list never shows its users)"""
    s = await _scene(db)
    caller = await _limited(db, s)
    await assign(db, caller, await make_role(db, [P.CERTIFICATE_VIEW]), Node.post(s["p5"].id))
    h = headers(caller)
    assert await _listed(client, h, post_ids=[s["p1"].id, s["p5"].id]) == _c(s, "p1")
    _refused(await client.get(ALL_CERTIFICATES, params={"post_ids": [s["p5"].id]}, headers=h), "post_ids")
    _refused(await client.get(ALL_CERTIFICATES, params={"brigade_ids": [s["E"].id]}, headers=h), "brigade_ids")


async def test_one_field_wholly_outside_refuses_even_when_another_is_inside(client, db, headers):
    s = await _scene(db)
    h = headers(await _limited(db, s))
    _refused(await client.get(ALL_CERTIFICATES, params={"brigade_ids": [s["B"].id], "corps_ids": [s["D"].id]},
                              headers=h), "corps_ids")


# ----------------------------------------------------------------- label, serial, revocation
async def test_label_contains(client, db, headers):
    admin = await make_admin(db)
    user = await make_user(db)
    laptop = (await make_certificate_row(db, user, label="Petrenko - Laptop 50%")).id
    phone = (await make_certificate_row(db, user, label="Petrenko - phone")).id
    h = headers(admin)
    assert await _listed(client, h, label_contains="laptop") == {laptop}
    assert await _listed(client, h, label_contains="PETRENKO") == {laptop, phone}
    assert await _listed(client, h, label_contains="  phone ") == {phone}  # trimmed as a label is
    assert await _listed(client, h, label_contains="50%") == {laptop}
    assert await _listed(client, h, label_contains="0%") == {laptop}
    assert await _listed(client, h, label_contains="%") == {laptop}


@pytest.mark.parametrize("value,code", [("x" * (LABEL_MAX_LENGTH + 1), "string_too_long"), ("lap\ttop", "certificate_label_invalid"),
                                        ("a\u202eb", "certificate_label_invalid"), ("   ", "certificate_label_invalid")])
async def test_label_contains_follows_the_label_grammar(client, db, headers, value, code):
    h = headers(await make_admin(db))
    response = await client.get(ALL_CERTIFICATES, params={"label_contains": value}, headers=h)
    assert _field_error(response, "label_contains") == code


async def test_label_contains_takes_a_whole_label(client, db, headers):
    """label_contains is as long as a label may be (LABEL_MAX_LENGTH)"""
    user = await make_user(db)
    label = "L" * LABEL_MAX_LENGTH
    row = (await make_certificate_row(db, user, label=label)).id
    assert await _listed(client, headers(await make_admin(db)), label_contains=label) == {row}


async def test_label_and_serial_never_reach_a_foreign_certificate(client, db, headers):
    """Column-value filters only narrow: a limited caller naming the label or serial of a certificate outside its
    rights gets nothing, never 403 and never that row"""
    s = await _scene(db)
    foreign = (await make_certificate_row(db, s["users"]["p5"], label="Shared name", serial="abc123")).id
    own = (await make_certificate_row(db, s["users"]["p1"], label="Shared name")).id
    h = headers(await _limited(db, s))
    assert await _listed(client, h, serial="ABC123") == set()
    assert await _listed(client, h, label_contains="Shared") == {own}
    admin = headers(await make_admin(db))
    assert await _listed(client, admin, serial="ABC123") == {foreign}


async def test_a_group_named_only_through_scope_group_view_gives_nothing(client, db, headers):
    """scope_group.view at the root makes a foreign brigade nameable (within: no 403), but the rows stay those of
    certificate.view and user.view: 200 and empty"""
    s = await _scene(db)
    caller = await _limited(db, s)
    await assign(db, caller, await make_role(db, [P.SCOPE_GROUP_VIEW]), ROOT)
    h = headers(caller)
    assert await _listed(client, h, brigade_ids=[s["E"].id]) == set()
    assert await _listed(client, h, corps_ids=[s["D"].id]) == set()
    assert await _listed(client, h, brigade_ids=[s["E"].id, s["B"].id]) == _c(s, "p1", "p2")


def _sql(query) -> str:
    return str(query.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}))


def test_the_filter_service_applies_post_ids_itself():
    """Defense in depth: post_ids narrow the query even without the home scope the route resolves"""
    query = CertificateFilterService.apply_filters(select(UserCertificate), CertificateCriteria(post_ids=[7, 8]))
    assert "users.post_id IN (7, 8)" in _sql(query)


@pytest.mark.parametrize("field", ["corps_ids", "brigade_ids"])
def test_the_filter_service_refuses_units_without_home_posts(field):
    """corps_ids / brigade_ids need the scope tree: the route resolves them into home_scope (home posts and home
    groups); without it the service refuses rather than ignore the filter (a list wider than asked)"""
    with pytest.raises(ValueError):
        CertificateFilterService.apply_filters(select(UserCertificate), CertificateCriteria(**{field: [3]}))
    query = CertificateFilterService.apply_filters(
        select(UserCertificate), CertificateCriteria(**{field: [3]}),
        home_scope=UserScope(posts=frozenset({9}), groups=frozenset({3})))
    assert "users.post_id IN (9)" in _sql(query) and "users.home_group_id IN (3)" in _sql(query)


@pytest.mark.parametrize("value,forms", [
    (" 0A:1B ", {"0a1b", "a1b"}),
    ("00:00", {"0000", "0"}),
    ("0", {"0"}),
    ("000", {"000", "0"}),
    ("0A1B", {"0a1b", "a1b"}),
    ("a1b", {"a1b"}),
])
async def test_login_serial_hashes_are_pinned(value, forms):
    """The login matches a serial by these hashes (auth/session/certificates.serial_hashes): exact sets, so a change of
    serial_forms cannot quietly change which stored rows a login finds"""
    assert serial_forms(value) == forms
    assert await serial_hashes(value) == {await hash_data(form) for form in forms}


async def test_serial_matches_both_forms(client, db, headers):
    """nginx writes two hex digits per byte in upper case ('0A1B'); the row stores lower case without leading zeros"""
    assert serial_forms("0A1B") == {"0a1b", "a1b"}
    assert serial_forms("0a:1b") == {"0a1b", "a1b"} and serial_forms("0A-1B") == {"0a1b", "a1b"}
    assert serial_forms("a1b") == {"a1b"} and serial_forms("00") == {"00", "0"}
    assert await serial_hashes("0A1B") == {await hash_data("0a1b"), await hash_data("a1b")}
    admin = await make_admin(db)
    user = await make_user(db)
    row = (await make_certificate_row(db, user, serial="a1b")).id
    await make_certificate_row(db, user, serial="a1b0")
    h = headers(admin)
    for value in ("0A1B", "a1b", "0a:1b", "A1B", "000a1b"):
        assert await _listed(client, h, serial=value) == {row}, value
    assert await _listed(client, h, serial="1b") == set()


@pytest.mark.parametrize("value", ["", "xyz", "0a 1b", "::", "0a::1b", "a" * 65])
async def test_serial_is_hex(client, db, headers, value):
    h = headers(await make_admin(db))
    response = await client.get(ALL_CERTIFICATES, params={"serial": value}, headers=h)
    assert response.status_code == 422, response.text


async def test_revoked_bounds_are_inclusive(client, db, headers):
    admin = await make_admin(db)
    user = await make_user(db)
    at = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    early = (await make_certificate_row(db, user, revoked_at=at - timedelta(days=1))).id
    exact = (await make_certificate_row(db, user, revoked_at=at)).id
    late = (await make_certificate_row(db, user, revoked_at=at + timedelta(days=1))).id
    await make_certificate_row(db, user)  # never revoked: no revoked range matches it
    h = headers(admin)
    assert await _listed(client, h, revoked_from=at.isoformat()) == {exact, late}
    assert await _listed(client, h, revoked_to=at.isoformat()) == {early, exact}
    assert await _listed(client, h, revoked_from=at.isoformat(), revoked_to=at.isoformat()) == {exact}
    assert await _listed(client, h, revoked_from=(at - timedelta(days=2)).isoformat()) == {early, exact, late}
