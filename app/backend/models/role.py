from datetime import datetime, timezone
from typing import TYPE_CHECKING, List, Optional

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.backend.models.role_assignment import RoleAssignment


class Role(SQLModel, table=True):
    __tablename__ = "roles"

    id: int = Field(default=None, primary_key=True)   # the type of a stored row: None only until the insert's flush
    name: str = Field(unique=True, index=True, max_length=100)
    display_name: str = Field(max_length=255)
    description: Optional[str] = Field(default=None, max_length=1000)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    is_deleted: bool = Field(default=False, index=True)
    # Built-in roles (one per UserType, owned by code and re-synced at every start) carry the type key here
    builtin_key: Optional[str] = Field(default=None, max_length=50, unique=True, index=True)
    # RoleKind: tree (assigned at a node, role_assignments) or system (assigned without a node,
    # system_role_assignments); holds only permissions of its level, never changes
    kind: str = Field(default="tree", max_length=10, sa_column_kwargs={"server_default": "tree"})

    # Relationships
    role_permissions: List["RolePermission"] = Relationship(back_populates="role", cascade_delete=True)
    assignments: List["RoleAssignment"] = Relationship(back_populates="role", cascade_delete=True)


class Permission(SQLModel, table=True):
    __tablename__ = "permissions"

    id: int = Field(default=None, primary_key=True)   # the type of a stored row: None only until the insert's flush
    name: str = Field(unique=True, index=True)
    display_name: str = Field(default="", max_length=255)
    description: str = Field(default="", max_length=1000)
    # PermissionLevel: tree or system; written when seeding inserts the row, changed only by a migration
    level: str = Field(default="tree", max_length=10, sa_column_kwargs={"server_default": "tree"})

    # Relationships
    role_permissions: List["RolePermission"] = Relationship(back_populates="permission", cascade_delete=True)


class RolePermission(SQLModel, table=True):
    __tablename__ = "role_permissions"
    __table_args__ = (UniqueConstraint("role_id", "permission_id", name="uq_role_permissions_role_permission"),)

    id: int = Field(default=None, primary_key=True)   # the type of a stored row: None only until the insert's flush
    role_id: int = Field(foreign_key="roles.id", index=True)
    permission_id: int = Field(foreign_key="permissions.id", index=True)

    # Relationships
    role: Role = Relationship(back_populates="role_permissions")
    permission: Permission = Relationship(back_populates="role_permissions")
