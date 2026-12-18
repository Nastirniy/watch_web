"""JWT behaviour of AuthService: EdDSA over the Ed25519 keyring (RFC 8037), the key picked by kid, iss and aud
checked, nothing but EdDSA accepted (RFC 8725)."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loguru import logger

from app.backend.auth.service import AuthService
from app.backend.auth.tokens import keys as token_keys
from app.backend.auth.tokens import signing as token_signing
from app.backend.auth.tokens.keys import activate_pending, add_pending, prune
from app.backend.auth.tokens.signing import token_keyring
from app.backend.config import settings
from tests.auth.helpers import (
    hand_made_token,
    sign_with_active_key,
    use_token_keyring,
    utc_now,
    valid_token_claims,
)
from tests.helpers import token_claims, token_header


def _rotate(directory):
    add_pending(directory, utc_now())
    activate_pending(directory, utc_now())


def test_access_token_is_eddsa_with_kid():
    header = token_header(AuthService.create_access_token(7, session_id="s"))
    assert header == {"alg": "EdDSA", "kid": token_keyring().current().active.kid, "typ": "JWT"}


def test_refresh_token_is_eddsa_with_kid():
    header = token_header(AuthService.create_refresh_token(7, session_id="s"))
    assert header == {"alg": "EdDSA", "kid": token_keyring().current().active.kid, "typ": "JWT"}


def test_tokens_carry_iss_and_aud():
    for token in (AuthService.create_access_token(7, session_id="s"), AuthService.create_refresh_token(7, session_id="s")):
        claims = token_claims(token)
        assert claims["iss"] == settings.security.token_issuer == "watch-web"
        assert claims["aud"] == settings.security.token_audience == "watch-web-api"


def test_access_token_verifies():
    claims = AuthService.verify_token(AuthService.create_access_token(7, session_id="s"), "access")
    assert claims is not None and claims["sub"] == "7" and claims["sid"] == "s"


def test_hs256_token_is_refused():
    active = token_keyring().current().active
    public_pem = active.public_key.public_bytes(serialization.Encoding.PEM,
                                                serialization.PublicFormat.SubjectPublicKeyInfo)
    plain = jwt.encode(valid_token_claims(), "any-secret-" * 4, algorithm="HS256", headers={"kid": active.kid})
    confused = hand_made_token({"alg": "HS256", "kid": active.kid, "typ": "JWT"}, valid_token_claims(),
                               hmac_secret=public_pem)                  # the key confusion attack
    assert AuthService.verify_token(plain, "access") is None
    assert AuthService.verify_token(confused, "access") is None


def test_alg_none_is_refused():
    header = {"alg": "none", "kid": token_keyring().current().active.kid, "typ": "JWT"}
    assert AuthService.verify_token(hand_made_token(header, valid_token_claims()), "access") is None


@pytest.mark.parametrize("claim", ["iss", "aud"])
def test_wrong_audience_or_issuer_is_refused(claim):
    assert AuthService.verify_token(sign_with_active_key(valid_token_claims(**{claim: "someone-else"})), "access") is None


@pytest.mark.parametrize("claim", ["iss", "aud", "sub", "jti", "exp", "iat", "nbf"])
def test_token_without_a_required_claim_is_refused(claim):
    assert AuthService.verify_token(sign_with_active_key(valid_token_claims(**{claim: None})), "access") is None


def test_token_signed_by_hand_with_the_active_key_verifies():
    """The control of the cases above: only the changed part makes them fail"""
    assert AuthService.verify_token(sign_with_active_key(valid_token_claims()), "access") is not None


def test_missing_kid_is_refused():
    assert AuthService.verify_token(sign_with_active_key(valid_token_claims(), headers={}), "access") is None


def test_unknown_kid_is_refused():
    token = jwt.encode(valid_token_claims(), Ed25519PrivateKey.generate(), algorithm="EdDSA",
                       headers={"kid": "unknown-kid"})
    assert AuthService.verify_token(token, "access") is None


def test_known_kid_with_another_key_is_refused():
    token = jwt.encode(valid_token_claims(), Ed25519PrivateKey.generate(), algorithm="EdDSA",
                       headers={"kid": token_keyring().current().active.kid})
    assert AuthService.verify_token(token, "access") is None


def test_token_of_retired_key_verifies(monkeypatch, tmp_path):
    directory = use_token_keyring(monkeypatch, tmp_path / "keys", reload_seconds=0)
    token = AuthService.create_access_token(7, session_id="s")
    old_kid = token_header(token)["kid"]
    _rotate(directory)
    assert token_keyring().current().active.kid != old_kid          # the cache took the rotation
    assert token_keyring().current().keys[old_kid].private_key is None
    assert AuthService.verify_token(token, "access") is not None
    assert token_header(AuthService.create_access_token(7, session_id="s"))["kid"] != old_kid


def test_token_of_pruned_key_is_refused(monkeypatch, tmp_path):
    directory = use_token_keyring(monkeypatch, tmp_path / "keys", reload_seconds=0)
    token = AuthService.create_access_token(7, session_id="s")
    _rotate(directory)
    assert prune(directory, utc_now(), timedelta(0)) == [token_header(token)["kid"]]
    assert AuthService.verify_token(token, "access") is None


def test_unknown_kid_rereads_at_most_once_per_interval(monkeypatch, tmp_path):
    now = [1000.0]
    use_token_keyring(monkeypatch, tmp_path / "keys", clock=lambda: now[0])
    token_keyring().current()                                        # the first load
    loads = []
    real_load = token_keys.load_keyring

    def counted_load(*args, **kwargs):
        loads.append(1)
        return real_load(*args, **kwargs)

    monkeypatch.setattr(token_keys, "load_keyring", counted_load)
    token = jwt.encode(valid_token_claims(), Ed25519PrivateKey.generate(), algorithm="EdDSA",
                       headers={"kid": "unknown-kid"})
    for _ in range(3):
        assert AuthService.verify_token(token, "access") is None
    assert len(loads) == 1
    now[0] += token_signing.KEYRING_RELOAD_SECONDS - 0.5           # still within the interval
    assert AuthService.verify_token(token, "access") is None
    assert len(loads) == 1
    now[0] += 1.0                                                    # the interval has passed: one more re-read
    for _ in range(3):
        assert AuthService.verify_token(token, "access") is None
    assert len(loads) == 2


def test_expired_within_leeway_verifies():  # jwt_leeway_seconds = 10
    token = AuthService.create_access_token(7, not_after=datetime.now(timezone.utc) - timedelta(seconds=5))
    assert AuthService.verify_token(token, "access") is not None


def test_expired_beyond_leeway_is_refused():
    token = AuthService.create_access_token(7, not_after=datetime.now(timezone.utc) - timedelta(seconds=60))
    assert AuthService.verify_token(token, "access") is None


def test_tampered_signature_is_refused():
    head, body, signature = AuthService.create_access_token(7, session_id="s").split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    assert AuthService.verify_token(".".join([head, body, flipped]), "access") is None


def test_refresh_token_is_not_an_access_token():
    assert AuthService.verify_token(AuthService.create_refresh_token(7, session_id="s"), "access") is None


def test_claims_have_the_registered_types():
    claims = token_claims(AuthService.create_access_token(7, session_id="s"))
    assert claims["sub"] == "7" and all(isinstance(claims[k], int) for k in ("exp", "iat", "nbf"))


@pytest.mark.parametrize("header_field", ["kid", "crit"])
def test_failure_log_names_only_the_error_class(header_field):
    attacker = "x\nFAKE_LOG_LINE Login successful"
    header = {"alg": "EdDSA", "typ": "JWT", "kid": token_keyring().current().active.kid}
    header[header_field] = attacker if header_field == "kid" else [attacker]
    token = hand_made_token(header, valid_token_claims()) + "AAAA"
    records = []
    sink = logger.add(lambda message: records.append(message.record["message"]), level="WARNING", format="{message}")
    try:
        assert AuthService.verify_token(token, "access") is None
    finally:
        logger.remove(sink)
    assert records and all("\n" not in text and "FAKE_LOG_LINE" not in text for text in records)
