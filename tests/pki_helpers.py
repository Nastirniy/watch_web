"""Throwaway certificate authorities and leaves for the PKI tests (never a real key)"""
import base64
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.session.certificates import certificate_values
from app.backend.auth.tree.scope import Node
from app.backend.enums.general import UserType
from app.backend.enums.routes import AuthRoutes, UserRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.role import Role
from app.backend.models.user import User
from app.backend.models.user_certificate import UserCertificate
from app.backend.pki.package import generate_key
from app.backend.pki.profile import build_client_ca, build_client_certificate
from app.backend.signer.settings import SignerSettings
from tests.helpers import assign, make_admin, make_user, nginx_headers


@lru_cache(maxsize=1)
def client_ca() -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    return build_client_ca(key_size=2048)


@lru_cache(maxsize=1)
def legacy_root() -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    """A self-signed root without extensions, like the one gencert.sh makes"""
    key = generate_key(2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "legacy root")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    return cert, key


@lru_cache(maxsize=1)
def ed25519_ca() -> tuple[x509.Certificate, ed25519.Ed25519PrivateKey]:
    """A CA with every CA extension but an Ed25519 key: the client CA must be RSA (pki/profile.py)"""
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ed25519 ca")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False,
        ), critical=True)
        .sign(key, None)
    )
    return cert, key


def make_leaf(ca: tuple, label: str = "Test device", days: int = 30,
              now: Optional[datetime] = None) -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    key = generate_key(2048)
    return build_client_certificate(ca[0], ca[1], key.public_key(), label, days, now), key


def pem(obj) -> bytes:
    """PEM of a certificate or a CRL"""
    return obj.public_bytes(serialization.Encoding.PEM)


def write_ca_files(directory: Path, ca: tuple, password: str = "") -> tuple[Path, Path]:
    """Write the certificate and the (optionally encrypted) key of a CA; returns (cert_path, key_path)"""
    encryption = (serialization.BestAvailableEncryption(password.encode()) if password
                  else serialization.NoEncryption())
    cert_path, key_path = directory / "ca.crt", directory / "ca.key"
    cert_path.write_bytes(pem(ca[0]))
    key_path.write_bytes(ca[1].private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption))
    return cert_path, key_path


class DownTransport(httpx.AsyncBaseTransport):
    """A signer that does not answer (socket gone, service stopped)"""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("signer is down", request=request)


LOGIN = V1.path(AuthRoutes.LOGIN)
CREATE_USER = V1.path(UserRoutes.ROOT)
# openssl x509 -noout -subject -nameopt RFC2253 of a certificate with CN "Ivan Petrenko" written in Cyrillic
CYRILLIC_CN = "\u0406\u0432\u0430\u043d \u041f\u0435\u0442\u0440\u0435\u043d\u043a\u043e"
CYRILLIC_DN = r"CN=\D0\86\D0\B2\D0\B0\D0\BD \D0\9F\D0\B5\D1\82\D1\80\D0\B5\D0\BD\D0\BA\D0\BE"


async def create_certificate_user(client, db, headers, username: str, cert: x509.Certificate) -> int:
    admin = await make_admin(db)
    created = await client.post(
        CREATE_USER, headers=headers(admin),
        files={"certificate": ("cert.pem", pem(cert), "application/x-pem-file")},
        data={"username": username, "username_alias": "Alias", "user_type": "system_administrator"},
    )
    assert created.status_code == 200, created.text
    return created.json()["id"]


async def login_tokens(client, cert: x509.Certificate) -> dict:
    response = await client.post(LOGIN, headers=nginx_headers(cert))
    assert response.status_code == 200, response.text
    return response.json()


async def login_headers_of(client, cert: x509.Certificate) -> dict:
    """Headers of later requests: the token, plus the certificate headers nginx adds to every request"""
    tokens = await login_tokens(client, cert)
    return {**nginx_headers(cert), "Authorization": f"Bearer {tokens['access_token']}"}


def dev_login_fields(cert: x509.Certificate, cn: str) -> dict:
    values = certificate_values(pem(cert))
    return {
        "certificate_cn": cn,
        "certificate_serial": values.serial,
        "certificate_fingerprint": values.fingerprint,
    }


def certificate_upload_url(user_id: int) -> str:
    return V1.path(UserRoutes.USER_CERTIFICATE_UPLOAD, user_id=user_id)


async def post_certificate_file(client, headers, caller, user, data: bytes, label: str = "Office PC"):
    return await client.post(certificate_upload_url(user.id), headers=headers(caller),
                             files={"file": ("cert.pem", data, "application/x-pem-file")}, data={"label": label})


def loaded_package(body: dict):
    return pkcs12.load_pkcs12(base64.b64decode(body["p12_base64"]), body["password"].encode())


async def certificate_rows_of(db, user_id: int) -> list:
    """The certificate rows of the user as stored now (the routes write them through their own sessions)"""
    result = await db.exec(select(UserCertificate).where(col(UserCertificate.user_id) == user_id)
                           .order_by(UserCertificate.id).execution_options(populate_existing=True))
    return result.all()


async def certificate_audit_rows(db, action: str) -> list:
    result = await db.exec(select(AuditLog).where(col(AuditLog.resource_type) == "user_certificate",
                                                  col(AuditLog.action) == action).order_by(AuditLog.id))
    return result.all()


async def builtin_role_of_type(db, user_type: UserType) -> Role:
    return (await db.exec(select(Role).where(col(Role.builtin_key) == user_type.value))).one()


def problem_code_of(response) -> str:
    return response.json()["code"]


async def make_post_administrator(db, node: Node) -> User:
    user = await make_user(db, user_type=UserType.ADMINISTRATOR)
    await assign(db, user, await builtin_role_of_type(db, UserType.ADMINISTRATOR), node)
    return user


def public_pem(bits: int) -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


RSA_2048_PUBLIC_KEY_PEM = public_pem(2048)


def valid_sign_body() -> dict:
    return {"public_key_pem": RSA_2048_PUBLIC_KEY_PEM, "label": "Laptop", "validity_days": 30}


def signer_settings_for(tmp_path, **extra) -> SignerSettings:
    cert_path, key_path = write_ca_files(tmp_path, client_ca())
    return SignerSettings(ca_cert_path=str(cert_path), ca_key_path=str(key_path), **extra)
