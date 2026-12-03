"""JWT behaviour of AuthService, pinned without a JWT library: the compatibility token was signed by the previous library
(HS256), so a token issued before the library changed must keep verifying."""
import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from loguru import logger

from app.backend.auth.service import AuthService
from app.backend.config import settings
from tests.helpers import token_claims

COMPAT_SECRET = "compat-test-secret-0123456789abcdef0123456789abcdef"
# claims: sub "7", exp 4102444800 (2100-01-01), iat/nbf 1795737600, type access, jti compat-jti, sid compat-sid
JOSE_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiI3IiwiZXhwIjo0MTAyNDQ0ODAwLCJpYXQiOjE3OTU3Mzc2MDAsIm5iZiI6MTc5NTcz"
    "NzYwMCwidHlwZSI6ImFjY2VzcyIsImp0aSI6ImNvbXBhdC1qdGkiLCJzaWQiOiJjb21wYXQtc2lkIn0."
    "MUbo47-4dBLVnGCmu3UnLoSJZpCXVfysy6VgX-lZ67E"
)


@pytest.fixture
def compat_secret(monkeypatch):
    monkeypatch.setattr(settings.security, "secret_key", COMPAT_SECRET)


def test_token_signed_by_the_previous_library_verifies(compat_secret):
    claims = AuthService.verify_token(JOSE_TOKEN, "access")
    assert claims["sub"] == "7" and claims["sid"] == "compat-sid" and claims["jti"] == "compat-jti"


def test_expired_within_leeway_verifies(compat_secret):  # jwt_leeway_seconds = 10
    token = AuthService.create_access_token(7, not_after=datetime.now(timezone.utc) - timedelta(seconds=5))
    assert AuthService.verify_token(token, "access") is not None


def test_expired_beyond_leeway_is_refused(compat_secret):
    token = AuthService.create_access_token(7, not_after=datetime.now(timezone.utc) - timedelta(seconds=60))
    assert AuthService.verify_token(token, "access") is None


def test_tampered_signature_is_refused(compat_secret):
    head, body, signature = JOSE_TOKEN.split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    assert AuthService.verify_token(".".join([head, body, flipped]), "access") is None


def test_refresh_token_is_not_an_access_token(compat_secret):
    assert AuthService.verify_token(AuthService.create_refresh_token(7, session_id="s"), "access") is None


def test_other_algorithm_is_refused(monkeypatch):
    monkeypatch.setattr(settings.security, "secret_key", "k" * 64)  # HS512 asks for a key of at least 64 bytes
    monkeypatch.setattr(settings.security, "algorithm", "HS512")
    token = AuthService.create_access_token(7)
    monkeypatch.setattr(settings.security, "algorithm", "HS256")
    assert AuthService.verify_token(token, "access") is None


def test_claims_have_the_registered_types(compat_secret):
    claims = token_claims(AuthService.create_access_token(7, session_id="s"))
    assert claims["sub"] == "7" and all(isinstance(claims[k], int) for k in ("exp", "iat", "nbf"))


def test_failure_log_names_only_the_error_class(compat_secret):
    def segment(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    attacker = "x\nFAKE_LOG_LINE Login successful"
    token = ".".join([segment({"alg": "HS256", "typ": "JWT", "crit": [attacker]}), segment({"sub": "7"}), "AAAA"])
    records = []
    sink = logger.add(lambda message: records.append(message.record["message"]), level="WARNING", format="{message}")
    try:
        assert AuthService.verify_token(token, "access") is None
    finally:
        logger.remove(sink)
    assert records and all("\n" not in text and "FAKE_LOG_LINE" not in text for text in records)
