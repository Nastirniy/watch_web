from sqlmodel import SQLModel

from .audit import AuditLog
from .audit_settings import AuditSetting
from .idempotency_key import IdempotencyKey
from .media import MediaFile
from .media_format import MediaFormat
from .observation import Category, Observation, ObservationFrequency, ObservationTag, SignalType, Tag
from .observation_unit import ObservationUnit
from .outbox_event import OutboxEvent
from .pending_move import MoveLock, PendingMove
from .place import Place, PlaceEdition
from .post import Post
from .role import Permission, Role, RolePermission
from .role_assignment import RoleAssignment
from .scope_group import ScopeGroup
from .scope_tree_change import ScopeTreeChange, configure_scope_tree_changes
from .storyboard import VideoStoryboard
from .system_role_assignment import SystemRoleAssignment
from .upload_session import UploadSession
from .user import User, UserSession
from .user_certificate import CertificateAuthorityState, UserCertificate
from .user_guide import UserGuide, UserGuideFile
from .worker import WorkerHeartbeat

__all__ = [
    'User', 'UserSession', 'UserCertificate', 'CertificateAuthorityState',
    'Role', 'Permission', 'RolePermission', 'RoleAssignment', 'SystemRoleAssignment',
    'Post', 'Place', 'PlaceEdition', 'ScopeGroup',
    'SignalType', 'Category',
    'Observation', 'ObservationFrequency', 'Tag', 'ObservationTag', 'MediaFile',
    'AuditLog', 'AuditSetting', 'WorkerHeartbeat', 'MediaFormat', 'UploadSession', 'VideoStoryboard',
    'ObservationUnit', 'UserGuide', 'UserGuideFile', 'OutboxEvent', 'IdempotencyKey', 'MoveLock', 'PendingMove', 'ScopeTreeChange', 'live_clause', 'metadata'
]

from .presence_properties import configure_presence_properties
from .session_liveness import live_clause
from .storyboard_properties import configure_storyboard_properties

configure_presence_properties()
configure_storyboard_properties()
configure_scope_tree_changes()

# The metadata after every model module above was imported: every table is on it
metadata = SQLModel.metadata
