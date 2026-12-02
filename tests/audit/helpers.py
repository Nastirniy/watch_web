"""Helpers of the audit tests"""
from app.backend.models.audit import AuditLog
from app.backend.models.role_assignment import scope_columns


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
