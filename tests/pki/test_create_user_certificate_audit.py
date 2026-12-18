"""POST /users with a certificate file writes the same audit row as POST /users/{id}/certificates/upload
(user_certificate.upload: label, serial, SHA-256 fingerprint, not_after) and publishes certificate.changed, in the
transaction of the user (owner list K2). A refused certificate leaves no user and no audit row."""
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.tree.scope import ROOT
from app.backend.config import settings
from app.backend.enums.audit import AuditEvent
from app.backend.enums.events import AUDIT_EVENT_TYPES, EventType
from app.backend.enums.general import CertificateSource
from app.backend.enums.routes import UserRoutes
from app.backend.models.audit import AuditLog
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.user import User
from app.backend.pki.authority import sha256_fingerprint
from tests.helpers import make_admin
from tests.pki_helpers import certificate_audit_rows, certificate_rows_of, legacy_root, make_leaf, pem


async def test_creating_a_user_with_a_certificate_audits_the_upload(client, db, headers, monkeypatch):
    monkeypatch.setattr(settings.events, "enabled", True)
    admin = await make_admin(db)
    cert, _ = make_leaf(legacy_root(), label="cn-audited")
    created = await client.post(
        V1.path(UserRoutes.ROOT), headers=headers(admin),
        data={"username": "audited", "username_alias": "Alias", "user_type": "viewer",
              "certificate_label": "Office laptop"},
        files={"certificate": ("cert.pem", pem(cert), "application/x-pem-file")})
    assert created.status_code == 200, created.text
    user = (await db.exec(select(User).where(col(User.username) == "audited"))).one()
    (row,) = await certificate_rows_of(db, user.id)
    assert row.source == CertificateSource.UPLOADED.value

    (audit,) = await certificate_audit_rows(db, "upload")
    assert audit.event == AuditEvent.USER_CERTIFICATE_UPLOAD.code
    assert audit.resource_id == row.id and audit.user_id == admin.id
    assert audit.params["username"] == "audited"
    assert audit.params["certificate_label"] == "Office laptop" and audit.params["certificate_serial"] == row.serial
    assert audit.params["sha256_fingerprint"] == sha256_fingerprint(cert) and audit.params["not_after"]
    assert ROOT.key not in (audit.params or {}).values()

    created_rows = (await db.exec(select(AuditLog).where(col(AuditLog.event) == AuditEvent.USER_CREATE.code))).all()
    assert len(created_rows) == 1 and created_rows[0].new_values["certificate_id"] == row.id

    assert AUDIT_EVENT_TYPES[AuditEvent.USER_CERTIFICATE_UPLOAD] is EventType.CERTIFICATE_CHANGED
    events = (await db.exec(select(OutboxEvent).where(col(OutboxEvent.type) == EventType.CERTIFICATE_CHANGED.value)
                            .execution_options(populate_existing=True))).all()
    assert len(events) == 1 and events[0].user_id == user.id


async def test_a_refused_certificate_leaves_no_audit_row(client, db, headers):
    admin = await make_admin(db)
    cert, _ = make_leaf(legacy_root(), label="cn-twice")
    files = {"certificate": ("cert.pem", pem(cert), "application/x-pem-file")}
    first = await client.post(V1.path(UserRoutes.ROOT), headers=headers(admin), files=files,
                              data={"username": "first", "username_alias": "A", "user_type": "viewer"})
    assert first.status_code == 200, first.text
    second = await client.post(V1.path(UserRoutes.ROOT), headers=headers(admin), files=files,
                               data={"username": "second", "username_alias": "B", "user_type": "viewer"})
    assert second.status_code == 400, second.text
    assert len(await certificate_audit_rows(db, "upload")) == 1
    assert (await db.exec(select(User.id).where(col(User.username) == "second"))).first() is None
