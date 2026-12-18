"""Production login with the client certificate as nginx forwards it (X-SSL-Client-*), and its sessions."""
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.x509.oid import NameOID
from loguru import logger
from sqlmodel import col, select, update

from app.backend.api.v1 import V1
from app.backend.auth.session.certificates import hash_data, parse_cn
from app.backend.enums.audit import AuditEvent
from app.backend.enums.routes import AuthRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.user import User, UserSession
from app.backend.models.user_certificate import UserCertificate
from tests.helpers import make_certificate, make_certificate_row, nginx_headers, openssl_rfc2253, token_claims
from tests.pki_helpers import CYRILLIC_CN, CYRILLIC_DN, LOGIN, create_certificate_user, login_headers_of, login_tokens

REFRESH = V1.path(AuthRoutes.REFRESH)
ME = V1.path(AuthRoutes.ME)


@pytest.mark.asyncio
# A fixed 159-bit serial like the profile makes (pytest-xdist: every worker must collect the same parameters)
@pytest.mark.parametrize("serial", [0x0A1B2C, 0x01, 0x1000, 0x3A0F5C2E7B19D4486A2B0C9E1F7D3A5B6C8E0F12])
async def test_login_with_the_serial_as_nginx_writes_it(client, db, headers, production, serial):
    """nginx sends 0x0A1B2C as "0A1B2C", the certificate upload stored "a1b2c": the login matches both forms"""
    cert = make_certificate("cn-serial", serial)
    await create_certificate_user(client, db, headers, "serialuser", cert)
    me = await client.get(ME, headers=await login_headers_of(client, cert))
    assert me.status_code == 200 and me.json()["username"] == "serialuser"


@pytest.mark.asyncio
async def test_unverified_certificate_is_refused(client, db, headers, production):
    cert = make_certificate("cn-unverified", 0x1234)
    await create_certificate_user(client, db, headers, "unverified", cert)
    response = await client.post(LOGIN, headers={**nginx_headers(cert), "X-SSL-Client-Verify": "FAILED:certificate has expired"})
    assert response.status_code == 401 and response.json()["code"] == "certificate_verification_failed"


async def _certificate_row(db, cert: x509.Certificate) -> UserCertificate:
    fingerprint_hash = await hash_data(nginx_headers(cert)["X-SSL-Client-Fingerprint"])
    return (await db.exec(select(UserCertificate).where(col(UserCertificate.fingerprint_hash) == fingerprint_hash))).one()


@pytest.mark.asyncio
async def test_a_user_logs_in_with_each_of_its_certificates(client, db, headers, production):
    """Several certificates per user (a renewal overlaps): each logs in as the user; revoking the old one refuses its
    login and leaves the new one's session"""
    old = make_certificate("cn-replace", 0x2222)
    user_id = await create_certificate_user(client, db, headers, "replaced", old)
    user = (await db.exec(select(User).where(col(User.id) == user_id))).one()
    new = make_certificate("cn-replace-new", 0x3333)
    await make_certificate_row(db, user, cert=new)

    old_session = await login_headers_of(client, old)
    new_session = await login_headers_of(client, new)
    for device in (old_session, new_session):
        me = await client.get(ME, headers=device)
        assert me.status_code == 200 and me.json()["username"] == "replaced", me.text

    row = await _certificate_row(db, old)
    row.revoked_at = datetime.now(timezone.utc)
    db.add(row)
    await db.commit()
    refused = await client.post(LOGIN, headers=nginx_headers(old))
    assert refused.status_code == 401 and refused.json()["code"] == "certificate_revoked"
    assert (await client.get(ME, headers=new_session)).status_code == 200


@pytest.mark.asyncio
async def test_session_is_bound_to_its_certificate(client, db, headers, production):
    """RFC 8705 style: a token works only with the certificate the session was opened with"""
    own = make_certificate("cn-bound", 0x4444)
    other = make_certificate("cn-other", 0x5555)
    await create_certificate_user(client, db, headers, "bound", own)
    await create_certificate_user(client, db, headers, "otheruser", other)
    tokens = await login_tokens(client, own)
    bearer = {"Authorization": f"Bearer {tokens['access_token']}"}

    assert (await client.get(ME, headers={**nginx_headers(own), **bearer})).status_code == 200
    stolen = await client.get(ME, headers={**nginx_headers(other), **bearer})
    assert stolen.status_code == 401 and stolen.json()["code"] == "token_certificate_mismatch"
    without = await client.get(ME, headers=bearer)
    assert without.status_code == 401 and without.json()["code"] == "token_certificate_mismatch", "no certificate, no use"

    refresh = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(other))
    assert refresh.status_code == 401 and refresh.json()["code"] == "token_certificate_mismatch"
    # the refused attempt retired nothing: the refresh token still works once, with its own certificate
    refresh = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(own))
    assert refresh.status_code == 200, refresh.text
    replay = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(own))
    assert replay.status_code == 401 and replay.json()["code"] == "invalid_refresh_token"
    # neither a refused attempt nor a replay within the grace window ends the session: the owner keeps working
    assert (await client.get(ME, headers={**nginx_headers(own), **bearer})).status_code == 200


@pytest.mark.asyncio
async def test_a_used_refresh_token_with_another_certificate_ends_the_session(client, db, headers, production,
                                                                              session_maker):
    """A used refresh token presented with another client certificate is a stolen copy: the answer stays
    token_certificate_mismatch and the session ends (refresh_token_reused), whatever the grace window"""
    own = make_certificate("cn-reused", 0x6666)
    other = make_certificate("cn-thief", 0x7777)
    await create_certificate_user(client, db, headers, "reused", own)
    await create_certificate_user(client, db, headers, "thief", other)
    tokens = await login_tokens(client, own)
    refreshed = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(own))
    assert refreshed.status_code == 200, refreshed.text

    stolen = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(other))
    assert stolen.status_code == 401 and stolen.json()["code"] == "token_certificate_mismatch", stolen.text
    sid = refreshed.json()["access_token"]
    async with session_maker() as fresh:
        stored = (await fresh.exec(select(UserSession).where(
            col(UserSession.id) == token_claims(sid)["sid"]))).one()
    assert (stored.end_reason, stored.revoke_cause) == ("revoked", "refresh_token_reused")
    me = await client.get(ME, headers={**nginx_headers(own), "Authorization": f"Bearer {sid}"})
    assert me.status_code == 401 and me.json()["code"] == "session_expired"


# ------------------------------------------------------------------ the subject DN as nginx writes it
def test_the_test_helper_writes_the_dn_as_openssl_does():
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CYRILLIC_CN)])
    assert openssl_rfc2253(name) == CYRILLIC_DN


@pytest.mark.asyncio
@pytest.mark.parametrize("dn, cn", [
    (CYRILLIC_DN, CYRILLIC_CN),
    (CYRILLIC_DN + r",O=\D0\A2\D0\9E\D0\92,C=UA", CYRILLIC_CN),
    (r"CN=Doe\, John,OU=Unit\+One,O=Example", "Doe, John"),
    (r"UID=7+CN=a\+b\; c\\d\"e\<f\>,O=x", 'a+b; c\\d"e<f>'),
    (r"CN=\#hash and space\ ,O=x", "#hash and space "),
    ("OU=Unit,CN=Plain Name,O=Org", "Plain Name"),
    ("CN=a=b,O=x", "a=b"),
    ("/C=UA/O=Org/CN=legacy-name", "legacy-name"),
    ("O=Org,C=UA", None),
    ("", None),
])
async def test_parse_cn_reads_the_openssl_rfc2253_form(dn, cn):
    assert await parse_cn(dn) == cn


@pytest.mark.asyncio
async def test_parse_cn_refuses_bytes_that_are_not_utf8():
    assert await parse_cn(r"CN=\D0\D0,O=x") is None


@pytest.mark.asyncio
async def test_login_with_a_cyrillic_common_name(client, db, headers, production):
    """nginx escapes every byte above 0x7F: the login reads the CN the certificate upload stored"""
    cert = make_certificate(CYRILLIC_CN, 0x6666)
    await create_certificate_user(client, db, headers, "cyrillic", cert)
    assert nginx_headers(cert)["X-SSL-Client-DN"] == CYRILLIC_DN
    me = await client.get(ME, headers=await login_headers_of(client, cert))
    assert me.status_code == 200 and me.json()["username"] == "cyrillic"


# ------------------------------------------------------------------ a session bound to a revoked certificate
@pytest.mark.asyncio
async def test_a_session_of_a_revoked_certificate_ends_on_its_next_request(client, db, headers, production):
    """A login racing a revocation: the revocation ran before the new session was stored, so the session is bound
    to a revoked certificate. Its next request or refresh ends it (revoked, certificate_revoked)."""
    old = make_certificate("cn-race", 0x7777)
    user_id = await create_certificate_user(client, db, headers, "racer", old)
    on_request = await login_tokens(client, old)
    on_refresh = await login_tokens(client, old)

    # the revocation as it lands after the logins: these sessions stayed live
    row = await _certificate_row(db, old)
    row.revoked_at = datetime.now(timezone.utc)
    db.add(row)
    await db.commit()

    me = await client.get(ME, headers={**nginx_headers(old), "Authorization": f"Bearer {on_request['access_token']}"})
    assert me.status_code == 401 and me.json()["code"] == "token_certificate_mismatch"
    refresh = await client.post(REFRESH, json={"refresh_token": on_refresh["refresh_token"]}, headers=nginx_headers(old))
    assert refresh.status_code == 401 and refresh.json()["code"] == "token_certificate_mismatch"

    db.expire_all()
    rows = (await db.exec(select(UserSession).where(col(UserSession.user_id) == user_id))).all()
    assert len(rows) == 2
    assert all((row.end_reason, row.revoke_cause) == ("revoked", "certificate_revoked") and row.ended_at for row in rows)
    again = await client.get(ME, headers={**nginx_headers(old), "Authorization": f"Bearer {on_request['access_token']}"})
    assert again.status_code == 401 and again.json()["code"] == "session_expired"


@pytest.mark.asyncio
async def test_the_current_refresh_token_with_another_certificate_is_audited(client, db, headers, production, session_maker):
    """The strongest theft signal: refused and the session stays, as before, and now one audit row says so, with the
    presenter's address. The refused attempt retires nothing: the token still works with its own certificate"""
    own = make_certificate("cn-audit-own", 0x6666)
    other = make_certificate("cn-audit-other", 0x7777)
    await create_certificate_user(client, db, headers, "auditowner", own)
    await create_certificate_user(client, db, headers, "auditother", other)
    tokens = await login_tokens(client, own)

    refused = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(other))
    assert refused.status_code == 401 and refused.json()["code"] == "token_certificate_mismatch", refused.text

    async with session_maker() as fresh:
        owner = (await fresh.exec(select(User).where(col(User.username) == "auditowner"))).one()
        rows = (await fresh.exec(select(AuditLog).where(
            col(AuditLog.event) == AuditEvent.SESSION_CERTIFICATE_MISMATCH.code))).all()
        live = (await fresh.exec(select(UserSession).where(col(UserSession.user_id) == owner.id))).one()
    assert [(row.user_id, row.resource_id, row.session_id) for row in rows] == [(owner.id, owner.id, live.id)]
    assert rows[0].params == {"username": "auditowner", "token_kind": "refresh"}
    assert live.ended_at is None and live.revoke_cause is None

    again = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(own))
    assert again.status_code == 200, again.text


@pytest.mark.asyncio
async def test_an_access_token_with_another_certificate_is_audited_once_in_the_interval(
        client, db, headers, production, session_maker):
    """The same signal on an ordinary request: refused, the session stays, one audit row. A client repeating the stolen
    token cannot flood the log: at most one row per session in the interval, the refresh path included"""
    own = make_certificate("cn-access-own", 0x8888)
    other = make_certificate("cn-access-other", 0x9999)
    await create_certificate_user(client, db, headers, "accessowner", own)
    await create_certificate_user(client, db, headers, "accessother", other)
    tokens = await login_tokens(client, own)
    bearer = {"Authorization": f"Bearer {tokens['access_token']}"}

    async def mismatch_rows():
        async with session_maker() as fresh:
            return (await fresh.exec(select(AuditLog).where(
                col(AuditLog.event) == AuditEvent.SESSION_CERTIFICATE_MISMATCH.code))).all()

    for _ in range(3):
        stolen = await client.get(ME, headers={**nginx_headers(other), **bearer})
        assert stolen.status_code == 401 and stolen.json()["code"] == "token_certificate_mismatch"
    refused = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(other))
    assert refused.status_code == 401
    rows = await mismatch_rows()
    assert len(rows) == 1 and rows[0].params == {"username": "accessowner", "token_kind": "access"}

    async with session_maker() as other_session:
        await other_session.exec(update(AuditLog).where(col(AuditLog.id) == rows[0].id).values(
            created_at=datetime.now(timezone.utc) - timedelta(minutes=6)))
        await other_session.commit()
    stolen = await client.get(ME, headers={**nginx_headers(other), **bearer})
    assert stolen.status_code == 401
    assert len(await mismatch_rows()) == 2
    assert (await client.get(ME, headers={**nginx_headers(own), **bearer})).status_code == 200, "the session stays"


@pytest.mark.asyncio
async def test_every_attempt_with_another_certificate_writes_a_warning(client, db, headers, production):
    """Owner, 2026-11-22: the audit row is written once in the interval, a warning in the log at every attempt
    (auth/dependencies.py, the refresh route); the token never reaches the log"""
    own = make_certificate("cn-log-own", 0xAAAA)
    other = make_certificate("cn-log-other", 0xBBBB)
    await create_certificate_user(client, db, headers, "logowner", own)
    await create_certificate_user(client, db, headers, "logother", other)
    tokens = await login_tokens(client, own)
    bearer = {"Authorization": f"Bearer {tokens['access_token']}"}

    lines = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    try:
        for _ in range(2):
            assert (await client.get(ME, headers={**nginx_headers(other), **bearer})).status_code == 401
        refused = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]}, headers=nginx_headers(other))
        assert refused.status_code == 401
    finally:
        logger.remove(sink)
    mismatch = [line for line in lines if "presented with another client certificate" in line]
    assert [line.split(" presented")[0] for line in mismatch] == ["Token", "Token", "Refresh token"]
    assert not any(tokens["access_token"] in line or tokens["refresh_token"] in line for line in lines)
