"""Helpers of the audit tests"""
from app.backend.auth.tree.scope import ROOT
from app.backend.enums.general import BuiltinRole, UserType
from app.backend.models.audit import AuditLog
from app.backend.models.role_assignment import scope_columns
from app.backend.models.user import User
from tests.helpers import assign, builtin_role, make_user


async def add_audit_row(db, event, params=None, scope=None, code=None, **columns) -> AuditLog:
    """An audit row as create_audit_log writes it (event None: an old row; code: a code the catalog does not know)"""
    if event is not None:
        resource_type, action = event.code.split(".", 1)
        columns.setdefault("resource_type", resource_type)
        columns.setdefault("action", action)
        columns.setdefault("category", event.category.value)
    row = AuditLog(event=event.code if event is not None else code, params=params,
                   **(scope_columns(scope) if scope is not None else {}), **columns)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def make_auditor(db) -> User:
    """A user holding only the built-in system role auditor (its type is system_administrator: the one type whose
    boundary lets a system role of the audit log act)"""
    user = await make_user(db, user_type=UserType.SYSTEM_ADMINISTRATOR)
    await assign(db, user, await builtin_role(db, BuiltinRole.AUDITOR), ROOT)
    return user
