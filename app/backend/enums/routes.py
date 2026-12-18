"""Every URL of the service, as enums. No route path is written anywhere else.

- APIVersionRoutes: the published API versions; the value is the prefix of a version (app/backend/api/vN).
- Resource groups (AuthRoutes, UserRoutes, ...): BASE is the prefix of the resource router, every other
  member a path relative to it. A full path comes from the version that publishes the group:
  V1.path(UserRoutes.USER_BY_ID, user_id=1) (app/backend/api/versioning.py).
- DocsRoutes: the OpenAPI document of a version and its viewers, relative to the version prefix
  (V1.path(DocsRoutes.OPENAPI_JSON) is /api/v1/openapi.json); every version serves its own.
- SystemRoutes: outside any version, the values are full paths.
"""
from enum import Enum, IntEnum


class APIVersionRoutes(str, Enum):
    """Published API versions; the value is the prefix of the version's router"""
    V1 = "/api/v1"


class DocsRoutes(str, Enum):
    """OpenAPI document of a version and its viewers, relative to the version prefix (api/versioning.py)"""
    BASE = ""
    OPENAPI_JSON = "/openapi.json"
    SWAGGER_UI = "/docs"
    SWAGGER_UI_OAUTH2_REDIRECT = "/docs/oauth2-redirect"
    REDOC = "/redoc"

    @staticmethod
    def tag() -> str:
        return "DOCS"


class SystemRoutes(str, Enum):
    """System routes outside any API version"""
    BASE = ""
    HEALTH = "/health"
    # Whether this process may take requests (database reachable, schema in range): compose healthcheck, release.sh
    HEALTH_READY = "/health/ready"
    # RFC 9457 problem type documentation: the "type" URI of every error points here
    PROBLEMS = "/problems"
    PROBLEM_BY_CODE = "/problems/{code}"
    # nginx asks it (auth_request) before it serves a public /media-images/ URL: 204 while the media is live, else 404;
    # no published location reaches it (nginx-app.conf /_media_image_auth, api/system/media_images.py)
    MEDIA_IMAGE_ACCESS = "/internal/media-images/{media_id}"

    @staticmethod
    def tag() -> str:
        return "SYSTEM"


class AuthRoutes(str, Enum):
    """Authentication and authorization routes"""
    BASE = "/auth"
    LOGIN = "/login"
    REFRESH = "/refresh"
    LOGOUT = "/logout"
    ME = "/me"
    SESSIONS = "/sessions"
    CHECK_PERMISSION = "/check-permission"
    ROUTE_ACCESS = "/route-access"
    WORKSPACES = "/workspaces"

    @staticmethod
    def tag() -> str:
        return "AUTHENTICATION"


class PostRoutes(str, Enum):
    """Post/content management routes"""
    BASE = "/posts"
    ROOT = "/"  # collection: list and create (the trailing slash is part of the published path)
    POST_BY_ID = "/{post_id}"
    POST_ARCHIVE = "/{post_id}/archive"
    POST_RESTORE = "/{post_id}/restore"
    POST_OBSERVATION_STATS = "/{post_id}/observation-stats"

    @staticmethod
    def tag() -> str:
        return "POSTS"


class ScopeGroupRoutes(str, Enum):
    """Scope groups: nested groups of posts"""
    BASE = "/scope-groups"
    ROOT = "/"  # collection: list and create
    TREE = "/tree"
    GROUP_BY_ID = "/{group_id}"
    GROUP_ARCHIVE = "/{group_id}/archive"
    GROUP_RESTORE = "/{group_id}/restore"

    @staticmethod
    def tag() -> str:
        return "SCOPE_GROUPS"


class CorpsRoutes(str, Enum):
    """Corps: the top units of the organisation (scope groups of kind corps, directly under the root)"""
    BASE = "/corps"
    ROOT = "/"  # collection: list and create
    CORPS_BY_ID = "/{corps_id}"
    CORPS_ARCHIVE = "/{corps_id}/archive"
    CORPS_RESTORE = "/{corps_id}/restore"
    CORPS_BRIGADES = "/{corps_id}/brigades"
    CORPS_POSTS = "/{corps_id}/posts"
    CORPS_OBSERVATION_STATS = "/{corps_id}/observation-stats"

    @staticmethod
    def tag() -> str:
        return "CORPS"


class BrigadeRoutes(str, Enum):
    """Brigades: units inside a corps (scope groups of kind brigade)"""
    BASE = "/brigades"
    ROOT = "/"  # collection: list and create
    BRIGADE_BY_ID = "/{brigade_id}"
    BRIGADE_ARCHIVE = "/{brigade_id}/archive"
    BRIGADE_RESTORE = "/{brigade_id}/restore"
    BRIGADE_POSTS = "/{brigade_id}/posts"
    BRIGADE_OBSERVATION_STATS = "/{brigade_id}/observation-stats"

    @staticmethod
    def tag() -> str:
        return "BRIGADES"


class MoveRoutes(str, Enum):
    """Queued moves: a move of a post, a group or a brigade that waits for the uploads below it"""
    BASE = "/moves"
    MOVE_BY_ID = "/{move_id}"
    MOVE_CANCEL = "/{move_id}/cancel"

    @staticmethod
    def tag() -> str:
        return "MOVES"


class ObservationRoutes(str, Enum):
    """Observation management routes"""
    BASE = "/observations"
    CREATE = "/create"
    LIST_ALL = "/list-all"
    REPORT = "/report"
    REPORT_TYPES = "/report/types"
    OBSERVATION_BY_ID = "/{observation_id}"
    OBSERVATION_ARCHIVE = "/{observation_id}/archive"
    OBSERVATION_RESTORE = "/{observation_id}/restore"
    MARK_DISAPPEARED = "/{observation_id}/disappeared"
    OBSERVATION_FREQUENCIES = "/{observation_id}/frequencies"
    OBSERVATION_FREQUENCY_BY_ID = "/{observation_id}/frequencies/{frequency_id}"
    OBSERVATION_FREQUENCY_ARCHIVE = "/{observation_id}/frequencies/{frequency_id}/archive"
    OBSERVATION_FREQUENCY_RESTORE = "/{observation_id}/frequencies/{frequency_id}/restore"

    @staticmethod
    def tag() -> str:
        return "OBSERVATIONS"


class MediaRoutes(str, Enum):
    """Media file management routes"""
    BASE = "/media"
    ROOT = "/"  # collection: list
    FORMATS = "/formats"
    UPLOAD = "/upload"
    NGINX_UPLOAD = "/nginx-upload"
    # Resumable uploads (see UPLOADS.md)
    UPLOADS = "/uploads"
    UPLOAD_SESSION = "/uploads/{upload_id}"
    UPLOAD_SESSION_COMPLETE = "/uploads/{upload_id}/complete"
    UPLOAD_SESSION_ABORT = "/uploads/{upload_id}/abort"
    MEDIA_ARCHIVE = "/{media_id}/archive"
    MEDIA_RESTORE = "/{media_id}/restore"
    MEDIA_STREAM = "/{media_id}/stream"
    MEDIA_DOWNLOAD = "/{media_id}/download"
    MEDIA_INFO = "/{media_id}/info"
    MEDIA_THUMBNAIL = "/{media_id}/thumbnail"
    MEDIA_STORYBOARD = "/{media_id}/storyboard"
    MEDIA_THUMBNAIL_REGENERATE = "/{media_id}/thumbnail/regenerate"
    MEDIA_SHARE = "/{media_id}/share"
    POSTERS_STATUS = "/posters/status"
    POSTERS_RECONCILE = "/posters/reconcile"
    LIST_ALL_ATTACHED_MEDIA = "/list-all-attached"
    STORAGE_STATISTICS = "/statistics"

    @staticmethod
    def tag() -> str:
        return "MEDIA"


class UserRoutes(str, Enum):
    """User management routes"""
    BASE = "/users"
    ROOT = "/"  # collection: list and create
    USER_BY_ID = "/{user_id}"
    USER_ARCHIVE = "/{user_id}/archive"
    USER_RESTORE = "/{user_id}/restore"
    USER_SESSIONS = "/{user_id}/sessions"
    USER_SESSIONS_END = "/{user_id}/sessions/end"
    USER_SESSION_END = "/{user_id}/sessions/{session_id}/end"
    # Role assignments of a user: a role held at a node of the scope tree (root, scope group, post)
    USER_ASSIGNMENTS = "/{user_id}/assignments"
    USER_ASSIGNMENT_BY_ID = "/{user_id}/assignments/{assignment_id}"
    # System role assignments of a user: a system role, without a node (authorization v3)
    USER_SYSTEM_ASSIGNMENTS = "/{user_id}/system-assignments"
    USER_SYSTEM_ASSIGNMENT_BY_ID = "/{user_id}/system-assignments/{assignment_id}"
    # Client certificates of a user (api/v1/user_certificates.py): list and issue, upload a file, one, re-download
    USER_CERTIFICATES = "/{user_id}/certificates"
    USER_CERTIFICATE_UPLOAD = "/{user_id}/certificates/upload"  # registered before /{certificate_id}
    USER_CERTIFICATE_BY_ID = "/{user_id}/certificates/{certificate_id}"
    USER_CERTIFICATE_EXPORT = "/{user_id}/certificates/{certificate_id}/export"
    USER_CERTIFICATE_REVOKE = "/{user_id}/certificates/{certificate_id}/revoke"

    @staticmethod
    def tag() -> str:
        return "USERS"


class RoleRoutes(str, Enum):
    """Role management routes"""
    BASE = "/roles"
    ROOT = "/"  # collection: list and create
    ROLE_BY_ID = "/{role_id}"  # DELETE here is the permanent delete (role.delete)
    ROLE_ARCHIVE = "/{role_id}/archive"
    ROLE_RESTORE = "/{role_id}/restore"
    ROLE_CLONE = "/{role_id}/clone"
    ROLE_PERMISSIONS = "/{role_id}/permissions"
    ROLE_PERMISSION_BY_ID = "/{role_id}/permissions/{permission_id}"
    ALL_PERMISSIONS = "/list-all-permissions"

    @staticmethod
    def tag() -> str:
        return "ROLES"


class UserTypeRoutes(str, Enum):
    """The catalog of user types"""
    BASE = "/user-types"
    ROOT = "/"

    @staticmethod
    def tag() -> str:
        return "USER_TYPES"


class MediaFormatRoutes(str, Enum):
    """Accepted file formats: media and documents (administration dictionary)"""
    BASE = "/media-formats"
    LIST_ALL = "/list-all"
    CREATE = "/create"
    FORMAT_BY_ID = "/{format_id}"
    FORMAT_ARCHIVE = "/{format_id}/archive"
    FORMAT_RESTORE = "/{format_id}/restore"

    @staticmethod
    def tag() -> str:
        return "MEDIA_FORMATS"


class CategoryRoutes(str, Enum):
    """Category management routes"""
    BASE = "/categories"
    LIST_ALL = "/list-all"
    CREATE = "/create"
    CATEGORY_BY_ID = "/{category_id}"
    CATEGORY_ARCHIVE = "/{category_id}/archive"
    CATEGORY_RESTORE = "/{category_id}/restore"
    CATEGORY_SIGNAL_TYPES = "/{category_id}/signal-types"

    @staticmethod
    def tag() -> str:
        return "CATEGORIES"


class SignalTypeRoutes(str, Enum):
    """Signal type management routes"""
    BASE = "/signal-types"
    LIST_ALL = "/list-all"
    CREATE = "/create"
    SIGNAL_TYPE_BY_ID = "/{signal_type_id}"
    SIGNAL_TYPE_ARCHIVE = "/{signal_type_id}/archive"
    SIGNAL_TYPE_RESTORE = "/{signal_type_id}/restore"

    @staticmethod
    def tag() -> str:
        return "SIGNAL_TYPES"


class TagRoutes(str, Enum):
    """Tag management routes"""
    BASE = "/tags"
    LIST_ALL = "/list-all"
    CREATE = "/create"
    TAG_BY_ID = "/{tag_id}"
    TAG_ARCHIVE = "/{tag_id}/archive"
    TAG_RESTORE = "/{tag_id}/restore"

    @staticmethod
    def tag() -> str:
        return "TAGS"


class GuideRoutes(str, Enum):
    """User guides: the help section, titled entries with their files (api/v1/guides.py)"""
    BASE = "/guides"
    ROOT = "/"  # collection: list and create
    GUIDE_BY_ID = "/{guide_id}"
    GUIDE_ARCHIVE = "/{guide_id}/archive"
    GUIDE_RESTORE = "/{guide_id}/restore"
    # Files of a guide: upload (multipart), download (attachment), archive and restore; never deleted
    FILES = "/{guide_id}/files"
    FILE_DOWNLOAD = "/{guide_id}/files/{file_id}/download"
    FILE_ARCHIVE = "/{guide_id}/files/{file_id}/archive"
    FILE_RESTORE = "/{guide_id}/files/{file_id}/restore"

    @staticmethod
    def tag() -> str:
        return "GUIDES"


class PlaceRoutes(str, Enum):
    """Places of Ukraine: the dictionary of administrative units and settlements (api/v1/places.py)"""
    BASE = "/places"
    ROOT = "/"  # collection: search and create
    EDITIONS = "/editions"
    PLACE_BY_ID = "/{place_id}"
    PLACE_CHILDREN = "/{place_id}/children"
    PLACE_ARCHIVE = "/{place_id}/archive"
    PLACE_RESTORE = "/{place_id}/restore"
    PLACE_MERGE = "/{place_id}/merge"

    @staticmethod
    def tag() -> str:
        return "PLACES"


class SearchRoutes(str, Enum):
    """Unified search routes"""
    BASE = "/search"
    OBSERVATIONS = "/observations"
    USERS = "/users"
    POSTS = "/posts"
    ROLES = "/roles"
    CATEGORIES = "/categories"
    SIGNAL_TYPES = "/signal-types"
    TAGS = "/tags"
    MEDIA = "/media"
    MEDIA_FORMATS = "/media-formats"

    @staticmethod
    def tag() -> str:
        return "SEARCH"


class StatisticsRoutes(str, Enum):
    """Administration dashboard statistics"""
    BASE = "/statistics"
    ROOT = "/"

    @staticmethod
    def tag() -> str:
        return "STATISTICS"


class CertificateRoutes(str, Enum):
    """Client certificates and the authority that signs them"""
    BASE = "/certificates"
    ROOT = "/"  # collection: the certificates of every user in the caller's scope
    AUTHORITY = "/authority"

    @staticmethod
    def tag() -> str:
        return "CERTIFICATES"


class DatabaseRoutes(str, Enum):
    """Database and backup status (read-only; backups are made and restored by cli/db_backup.py)"""
    BASE = "/database"
    STATUS = "/status"
    BACKUPS = "/backups"

    @staticmethod
    def tag() -> str:
        return "DATABASE"


class AuditRoutes(str, Enum):
    """The audit log: reading, the export, the category settings. Rows are removed only by the audit-purge tool service
    (cli/audit.py), never by a route."""
    BASE = "/audit-logs"
    ROOT = "/"  # collection: list, newest first
    EVENTS = "/events"  # the event catalog; registered before /{audit_id}
    SETTINGS = "/settings"  # the switch and the retention of every category; registered before /{audit_id}
    EXPORT = "/export"  # the entries as a file (JSON lines or CSV); registered before /{audit_id}
    ENTRY_BY_ID = "/{audit_id}"

    @staticmethod
    def tag() -> str:
        return "AUDIT"


class EventRoutes(str, Enum):
    """The stream of events to the web client; served through an nginx location of its own"""
    BASE = "/events"
    STREAM = "/stream"

    @staticmethod
    def tag() -> str:
        return "EVENTS"


class SignerRoutes(str, Enum):
    """Paths of the signing service (a separate app on a Unix socket, not part of the main app)"""
    SIGN_CLIENT = "/sign/client"
    SIGN_CRL = "/sign/crl"
    HEALTH = "/health"


class Routes:
    """Every route group (tests/api/test_route_registry.py checks none is missing)"""
    API_VERSION = APIVersionRoutes
    DOCS = DocsRoutes
    SYSTEM = SystemRoutes
    AUTH = AuthRoutes
    POSTS = PostRoutes
    SCOPE_GROUPS = ScopeGroupRoutes
    CORPS = CorpsRoutes
    BRIGADES = BrigadeRoutes
    MOVES = MoveRoutes
    USER_TYPES = UserTypeRoutes
    STATISTICS = StatisticsRoutes
    OBSERVATIONS = ObservationRoutes
    MEDIA = MediaRoutes
    MEDIA_FORMATS = MediaFormatRoutes
    USERS = UserRoutes
    CERTIFICATES = CertificateRoutes
    ROLES = RoleRoutes
    CATEGORIES = CategoryRoutes
    SIGNAL_TYPES = SignalTypeRoutes
    TAGS = TagRoutes
    GUIDES = GuideRoutes
    PLACES = PlaceRoutes
    SEARCH = SearchRoutes
    DATABASE = DatabaseRoutes
    AUDIT = AuditRoutes
    EVENTS = EventRoutes


# The protocol between the api and the signer (services/certificates/signer_client.py, signer/app.py): every request names its
# version in this header; the signer refuses a missing or unknown one (409 protocol_unsupported). api and
# pki-signer run one release tag (RELEASE.md); a new version is a new member, kept while releases speak it.
SIGNER_PROTOCOL_HEADER = "X-Signer-Protocol"


class SignerProtocol(IntEnum):
    V1 = 1
