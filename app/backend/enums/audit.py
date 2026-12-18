"""Audit events: the catalog of everything the audit log records.

A code is the key of exactly ONE message in the web localization package (the rule of error codes). A member is
X = ("<resource>.<action>", event(AuditCategory.Y, "Title", **params)): the title is the fallback text (the web
localises by code), the params are what the message needs, SNAPSHOTTED when the row is written (a name as it was).
A param typed Optional[...] may be left out (create_audit_log drops an Optional param passed as None: absent, never
null); every other param is required at every write and never None.

Params named by an enum are typed str, never the enum: a value removed from the enum later must not turn the rows
that hold it into legacy.unknown. Their values (the web localises them; API.md, "Audit log", repeats this list):
- cause (session.end): SessionRevokeCause (enums/general.py): account_deactivated, account_archived,
  certificate_changed (rows before 024 only), ended_by_admin, user_type_changed, certificate_revoked,
  database_restored, refresh_token_reused
- reason (user_certificate.revoke): RevocationReason: unspecified, key_compromise, affiliation_changed, superseded,
  cessation_of_operation
- role_kind (role.*): RoleKind: tree, system
- group_kind (scope_group.*): ScopeGroupKind: group, corps, brigade
- frequency_kind (observation_frequency.*): FrequencyKind: rc, video
- user_type (user.create): UserType: viewer, operator, senior_operator, analyst, administrator, system_administrator
- media_type (media.create, upload_session.*): MediaType: image, video, audio, document
- node_kind (move.*): MoveNodeKind: post, group
- cause (move.cancelled): MoveCancelCause: requested, node_archived
- failure_code (move.failed): the problem code that refused the move when it ran
- via: how the change was made when it was not a request of the web client: cli (user.create, user_certificate.issue
  from the command line); base_roles (role_assignment.create / delete, cli/base_roles: the base role moved to the home
  of a user, no acting user); for media.create the upload transport: multipart, nginx_offload, resumable

- via (audit.purge): how the purge was started: retention (the daily timer), cli (an operator command)
- export_format (audit.export): AuditExportFormat: jsonl, csv
- coverage (audit.export): all (every row, audit.view) or limited (the rows of the caller's nodes)

Switches (table audit_settings, services/audit/settings.py): a category of SWITCHABLE that is switched off writes no
row, except the events of ALWAYS_WRITTEN, which no switch silences. The category audit is never switched off.

The events legacy.unknown and legacy.migrate are served only (SERVED_ONLY): create_audit_log refuses them, so the
params stored_event and details of legacy.unknown are never written.
"""
from enum import Enum
from typing import Any, Dict, FrozenSet, List, NamedTuple, Optional, Self


class AuditCategory(str, Enum):
    AUTHENTICATION = "authentication"  # login, logout, certificate login attempts
    ACCESS = "access"                  # users, roles, assignments, sessions ended by others, certificates
    STRUCTURE = "structure"            # posts, scope groups, unit history
    DATA = "data"                      # observations, frequencies, media, upload sessions, shares
    DICTIONARIES = "dictionaries"      # categories, signal types, tags, media formats, user guides
    READS = "reads"                    # searches (later downloads)
    EXPORTS = "exports"                # data leaving the system: report files
    SYSTEM = "system"                  # poster reconcile, restore reconcile, migrations
    AUDIT = "audit"                    # the audit log's own management; database restore / undo-restore


class AuditExportFormat(str, Enum):
    """The file formats of GET /audit-logs/export"""
    JSONL = "jsonl"     # one JSON object per line: the entry models of the list
    CSV = "csv"         # RFC 4180, a header line, JSON columns as JSON texts


# Categories that may be switched off; the audit category never (its rows are the record of the log itself)
SWITCHABLE: FrozenSet[AuditCategory] = frozenset(AuditCategory) - {AuditCategory.AUDIT}


class EventSpec(NamedTuple):
    category: AuditCategory
    title: str
    params: Dict[str, Any]


def event(category: AuditCategory, title: str, **params: Any) -> EventSpec:
    """category and title of an event; params are typed (Optional[...] may be left out)"""
    return EventSpec(category, title, params)


_A, _X, _S, _D = AuditCategory.AUTHENTICATION, AuditCategory.ACCESS, AuditCategory.STRUCTURE, AuditCategory.DATA
_DI, _R, _SY, _AU = (AuditCategory.DICTIONARIES, AuditCategory.READS, AuditCategory.SYSTEM, AuditCategory.AUDIT)
_E = AuditCategory.EXPORTS

_USER = dict(username=str)
_ASSIGN = dict(username=str, role_name=str)
# certificate_serial: legacy (migration 024) and configured rows have none
_CERT = dict(username=str, certificate_label=str, certificate_serial=Optional[str], sha256_fingerprint=Optional[str],
             not_after=Optional[str], reason=Optional[str], via=Optional[str], export_count=Optional[int],
             session_count=Optional[int])
_ROLE = dict(role_name=str, role_kind=str, cloned_from=Optional[str], cloned_from_id=Optional[int],
             permission=Optional[str])
# cascade_group_id: the unit whose archiving changed this row (absent on the unit's own row)
_POST = dict(post_name=str, post_code=str, cascade_group_id=Optional[int])
_GROUP = dict(group_name=str, group_kind=str, cascade_group_id=Optional[int])
# a queued move: target_group_id absent means directly under the root; a name may be gone when the row is written
_MOVE = dict(move_id=int, node_kind=str, node_id=int, node_name=Optional[str], target_group_id=Optional[int],
             target_name=Optional[str])
_OBS = dict(post_name=str, observation_id=int, signal_type_code=str)
_FREQ = dict(observation_id=int, frequency_kind=str)
_MEDIA = dict(observation_id=Optional[int], ttl_seconds=Optional[int])   # media of old data may have no observation
_CATEGORY = dict(category_name=str)
_TAG = dict(tag_name=str)
_GUIDE = dict(guide_title=str)
_GUIDE_FILE = dict(guide_title=str, file_name=str, size_bytes=int, sha256=str)
_SEARCH = dict(result_count=int)
# what a restore or undo-restore carried over (services/backups/carry_over.py) and how many AUTO_INCREMENTs it raised
_COUNTS = dict(kept_schema=str, revocation_count=int, added_certificate_count=int, added_user_count=int,
               crl_number=int, ended_session_count=int, raised_id_count=int, cancelled_move_count=Optional[int],
               reapplied_purge_count=Optional[int])


class AuditEvent(Enum):
    """Audit events: X = ("code", event(category, title, **params))"""

    _spec: EventSpec   # set on each member by __new__ (an annotation only: no member)

    def __new__(cls, value: str, spec: EventSpec) -> Self:
        member = object.__new__(cls)
        member._value_ = value
        member._spec = spec
        return member

    @property
    def code(self) -> str:
        return self._value_

    @property
    def spec(self) -> EventSpec:
        return self._spec

    @property
    def category(self) -> AuditCategory:
        return self._spec.category

    @property
    def title(self) -> str:
        return self._spec.title

    @property
    def params(self) -> Dict[str, Any]:
        return self._spec.params

    # authentication
    USER_LOGIN = ("user.login", event(_A, "User logged in", **_USER))
    AUTH_CERTIFICATE_LOGIN = ("auth.certificate_login", event(
        _A, "Certificate login attempt", certificate_cn=str, certificate_serial=str, matched=bool,
        certificate_id=Optional[int], certificate_fingerprint_prefix=Optional[str]))
    SESSION_LOGOUT = ("session.logout", event(_A, "User logged out", **_USER))
    # A valid token of a session came with another client certificate: refused, the session stays. token_kind: access
    # (an ordinary request) or refresh; at most one row per session in AuthService.CERTIFICATE_MISMATCH_AUDIT_INTERVAL
    SESSION_CERTIFICATE_MISMATCH = ("session.certificate_mismatch", event(
        _A, "Token presented with another client certificate", token_kind=str, **_USER))

    # access
    SESSION_END = ("session.end", event(
        _X, "Session ended", username=str, cause=str, session_count=Optional[int], ended_session_id=Optional[str]))
    USER_CREATE = ("user.create", event(_X, "User created", username=str, user_type=str, via=Optional[str]))
    USER_UPDATE = ("user.update", event(_X, "User updated", **_USER))
    USER_ARCHIVE = ("user.archive", event(_X, "User archived", **_USER))
    USER_RESTORE = ("user.restore", event(_X, "User restored", **_USER))
    ROLE_ASSIGNMENT_CREATE = ("role_assignment.create", event(
        _X, "Role assigned at a node", node_name=str, via=Optional[str], **_ASSIGN))
    ROLE_ASSIGNMENT_DELETE = ("role_assignment.delete", event(
        _X, "Role assignment removed from a node", node_name=str, via=Optional[str], **_ASSIGN))
    SYSTEM_ROLE_ASSIGNMENT_CREATE = ("system_role_assignment.create", event(_X, "System role assigned", **_ASSIGN))
    SYSTEM_ROLE_ASSIGNMENT_DELETE = ("system_role_assignment.delete", event(
        _X, "System role assignment removed", **_ASSIGN))
    USER_CERTIFICATE_ISSUE = ("user_certificate.issue", event(_X, "Certificate issued", **_CERT))
    USER_CERTIFICATE_UPLOAD = ("user_certificate.upload", event(_X, "Certificate uploaded", **_CERT))
    USER_CERTIFICATE_EXPORT = ("user_certificate.export", event(_X, "Certificate package exported", **_CERT))
    USER_CERTIFICATE_REVOKE = ("user_certificate.revoke", event(_X, "Certificate revoked", **_CERT))
    ROLE_CREATE = ("role.create", event(_X, "Role created", **_ROLE))
    ROLE_UPDATE = ("role.update", event(_X, "Role updated", **_ROLE))
    ROLE_ARCHIVE = ("role.archive", event(_X, "Role archived", **_ROLE))
    ROLE_RESTORE = ("role.restore", event(_X, "Role restored", **_ROLE))
    ROLE_CLONE = ("role.clone", event(_X, "Role cloned", **_ROLE))
    ROLE_DELETE = ("role.delete", event(_X, "Role deleted permanently", **_ROLE))
    ROLE_PERMISSION_ADD = ("role.permission_add", event(_X, "Permission added to a role", **_ROLE))
    ROLE_PERMISSION_REMOVE = ("role.permission_remove", event(_X, "Permission removed from a role", **_ROLE))

    # structure
    POST_CREATE = ("post.create", event(_S, "Post created", **_POST))
    POST_UPDATE = ("post.update", event(_S, "Post updated", via=Optional[str], **_POST))   # via: "match_posts" (cli/places)
    POST_ARCHIVE = ("post.archive", event(_S, "Post archived", **_POST))
    POST_RESTORE = ("post.restore", event(_S, "Post restored", **_POST))
    SCOPE_GROUP_CREATE = ("scope_group.create", event(_S, "Scope group created", **_GROUP))
    SCOPE_GROUP_UPDATE = ("scope_group.update", event(_S, "Scope group updated", **_GROUP))
    SCOPE_GROUP_ARCHIVE = ("scope_group.archive", event(_S, "Scope group archived", **_GROUP))
    SCOPE_GROUP_RESTORE = ("scope_group.restore", event(_S, "Scope group restored", **_GROUP))
    OBSERVATION_UNITS_FILL_HISTORY = ("observation_units.fill_history", event(
        _S, "Unit history filled", observation_count=int, row_count=int))
    MOVE_REQUESTED = ("move.requested", event(_S, "Move queued until the uploads below it end", **_MOVE))
    # forced: run at once over running uploads, which continue at the new place
    MOVE_COMPLETED = ("move.completed", event(_S, "Queued move completed", forced=Optional[bool], **_MOVE))
    MOVE_CANCELLED = ("move.cancelled", event(_S, "Queued move cancelled", cause=str, **_MOVE))
    MOVE_FAILED = ("move.failed", event(_S, "Queued move refused when it ran", failure_code=str, **_MOVE))

    # data
    OBSERVATION_CREATE = ("observation.create", event(_D, "Observation created", **_OBS))
    OBSERVATION_UPDATE = ("observation.update", event(_D, "Observation updated", **_OBS))
    OBSERVATION_DISAPPEAR = ("observation.disappear", event(_D, "Observation marked as disappeared", **_OBS))
    OBSERVATION_ARCHIVE = ("observation.archive", event(_D, "Observation archived", **_OBS))
    OBSERVATION_RESTORE = ("observation.restore", event(_D, "Observation restored", **_OBS))
    OBSERVATION_FREQUENCY_CREATE = ("observation_frequency.create", event(_D, "Frequency band added", **_FREQ))
    OBSERVATION_FREQUENCY_UPDATE = ("observation_frequency.update", event(_D, "Frequency band updated", **_FREQ))
    OBSERVATION_FREQUENCY_ARCHIVE = ("observation_frequency.archive", event(_D, "Frequency band archived", **_FREQ))
    OBSERVATION_FREQUENCY_RESTORE = ("observation_frequency.restore", event(_D, "Frequency band restored", **_FREQ))
    MEDIA_CREATE = ("media.create", event(
        _D, "Media uploaded", observation_id=int, file_name=str, media_type=str, via=Optional[str],
        upload_id=Optional[str]))
    MEDIA_ARCHIVE = ("media.archive", event(_D, "Media archived", **_MEDIA))
    MEDIA_RESTORE = ("media.restore", event(_D, "Media restored", **_MEDIA))
    MEDIA_SHARE = ("media.share", event(_D, "Media shared by link", **_MEDIA))
    UPLOAD_SESSION_CREATE = ("upload_session.create", event(
        _D, "Upload session opened", upload_id=str, media_type=Optional[str], observation_id=Optional[int],
        file_name=Optional[str]))
    UPLOAD_SESSION_ABORT = ("upload_session.abort", event(
        _D, "Upload session aborted", upload_id=str, media_type=Optional[str], observation_id=Optional[int],
        file_name=Optional[str]))

    # dictionaries
    CATEGORY_CREATE = ("category.create", event(_DI, "Category created", **_CATEGORY))
    CATEGORY_UPDATE = ("category.update", event(_DI, "Category updated", **_CATEGORY))
    CATEGORY_ARCHIVE = ("category.archive", event(_DI, "Category archived", **_CATEGORY))
    CATEGORY_RESTORE = ("category.restore", event(_DI, "Category restored", **_CATEGORY))
    TAG_CREATE = ("tag.create", event(_DI, "Tag created", **_TAG))
    TAG_UPDATE = ("tag.update", event(_DI, "Tag updated", **_TAG))
    TAG_ARCHIVE = ("tag.archive", event(_DI, "Tag archived", **_TAG))
    TAG_RESTORE = ("tag.restore", event(_DI, "Tag restored", **_TAG))
    SIGNAL_TYPE_CREATE = ("signal_type.create", event(_DI, "Signal type created", signal_type_code=str))
    SIGNAL_TYPE_UPDATE = ("signal_type.update", event(_DI, "Signal type updated", signal_type_code=str))
    SIGNAL_TYPE_ARCHIVE = ("signal_type.archive", event(_DI, "Signal type archived", signal_type_code=str))
    SIGNAL_TYPE_RESTORE = ("signal_type.restore", event(_DI, "Signal type restored", signal_type_code=str))
    MEDIA_FORMAT_CREATE = ("media_format.create", event(_DI, "Media format created", content_type=str))
    MEDIA_FORMAT_UPDATE = ("media_format.update", event(_DI, "Media format updated", content_type=str))
    MEDIA_FORMAT_ARCHIVE = ("media_format.archive", event(_DI, "Media format archived", content_type=str))
    MEDIA_FORMAT_RESTORE = ("media_format.restore", event(_DI, "Media format restored", content_type=str))
    USER_GUIDE_CREATE = ("user_guide.create", event(_DI, "User guide created", **_GUIDE))
    USER_GUIDE_UPDATE = ("user_guide.update", event(_DI, "User guide updated", **_GUIDE))
    USER_GUIDE_ARCHIVE = ("user_guide.archive", event(_DI, "User guide archived", **_GUIDE))
    USER_GUIDE_RESTORE = ("user_guide.restore", event(_DI, "User guide restored", **_GUIDE))
    USER_GUIDE_FILE_UPLOAD = ("user_guide_file.upload", event(_DI, "User guide file uploaded", **_GUIDE_FILE))
    USER_GUIDE_FILE_ARCHIVE = ("user_guide_file.archive", event(_DI, "User guide file archived", **_GUIDE_FILE))
    USER_GUIDE_FILE_RESTORE = ("user_guide_file.restore", event(_DI, "User guide file restored", **_GUIDE_FILE))
    # one row per real load of a codifier edition (cli places import): what the load changed
    PLACE_IMPORT = ("place.import", event(
        _DI, "Places edition loaded", order_number=str, edition_date=str, added=int, renamed=int, moved=int,
        recategorised=int, archived=int, restored=int))
    # A place added by hand (POST /places, or place_text of a post: via post), and what is done to it
    PLACE_CREATE = ("place.create", event(_DI, "Place created", place_name=str, parent_id=Optional[int], via=Optional[str]))
    PLACE_UPDATE = ("place.update", event(_DI, "Place updated", place_name=str))
    PLACE_ARCHIVE = ("place.archive", event(_DI, "Place archived", place_name=str))
    PLACE_RESTORE = ("place.restore", event(_DI, "Place restored", place_name=str))
    PLACE_MERGE = ("place.merge", event(
        _DI, "Place merged into another", place_name=str, target_id=int, target_name=str, moved_post_ids=List[int]))
    # cli places coordinates: coordinates of settlements set from a file
    PLACE_COORDINATES = ("place.coordinates", event(_DI, "Place coordinates loaded", file_name=str, updated_count=int))

    # reads
    SEARCH_OBSERVATIONS = ("search.observations", event(_R, "Observations searched", **_SEARCH))
    SEARCH_USERS = ("search.users", event(_R, "Users searched", **_SEARCH))
    SEARCH_POSTS = ("search.posts", event(_R, "Posts searched", **_SEARCH))
    SEARCH_ROLES = ("search.roles", event(_R, "Roles searched", **_SEARCH))
    SEARCH_CATEGORIES = ("search.categories", event(_R, "Categories searched", **_SEARCH))
    SEARCH_SIGNAL_TYPES = ("search.signal_types", event(_R, "Signal types searched", **_SEARCH))
    SEARCH_TAGS = ("search.tags", event(_R, "Tags searched", **_SEARCH))
    SEARCH_MEDIA = ("search.media", event(_R, "Media searched", **_SEARCH))
    SEARCH_MEDIA_FORMATS = ("search.media_formats", event(_R, "Media formats searched", **_SEARCH))

    # exports: report_type is the ObservationReportType value; coverage is "all" (every post of the data) or "limited"
    # (the caller's scope is narrower); file_sha256 is the hash of the file, which carries the request id inside;
    # dropped_count: the ids of the scope filters the owner rule dropped (every field together), absent when none
    OBSERVATION_REPORT_EXPORT = ("observation_report.export", event(
        _E, "Observation report exported", report_type=str, row_count=int, observation_count=int,
        result_post_count=int, coverage=str, file_sha256=str, dropped_count=Optional[int]))

    # system
    MEDIA_POSTERS_RECONCILE = ("media_posters.reconcile", event(
        _SY, "Video posters reconciled", failed_abandoned=int, queued_untracked=int, requeued_missing=int,
        retried_failed=int))
    DATABASE_RECONCILE = ("database.reconcile", event(
        _SY, "Files reconciled after a database restore", orphan_files=int, stale_derived=int,
        returned_originals=int, missing_originals=int, orphan_packages=int, failed=int))
    # A migration dropped a table (written raw by the migration, revision): old_values {columns, rows} is a full copy
    # of the rows, every column, or the part-th of part_count shares of them when one row would be too large;
    # row_count is the number of rows of the table (043_drop_legacy_tables)
    MIGRATION_TABLE_DROP = ("migration.table_drop", event(
        _SY, "Table dropped by a migration, its rows copied", table_name=str, revision=str, row_count=int, part=int,
        part_count=int))
    LEGACY_UNKNOWN = ("legacy.unknown", event(
        _SY, "Event recorded before the event catalog", action=str, resource_type=str, message=Optional[str],
        stored_event=Optional[str], details=Optional[Dict[str, Any]]))
    # served only: stored_event is the code the row holds when it has another one, details the stored details object
    # (rows written before the catalog kept their facts there)
    LEGACY_MIGRATE = ("legacy.migrate", event(
        _SY, "Rows written by a data migration", user_id=Optional[int], role_id=Optional[int]))

    # audit (a restore replaces the audit table itself)
    DATABASE_RESTORE = ("database.restore", event(
        _AU, "Database restored from a backup", backup_id=str, backup_label=str, backup_revision=str, **_COUNTS))
    DATABASE_UNDO_RESTORE = ("database.undo_restore", event(
        _AU, "Database restore undone", source_schema=str, **_COUNTS))
    # category_names: the categories whose switch or retention changed (old_values / new_values hold them in full)
    AUDIT_SETTINGS_UPDATE = ("audit.settings_update", event(
        _AU, "Audit settings changed", category_names=List[str]))
    # The record of rows removed for good (services/audit/retention.py; never purged itself): the rows of
    # category_name older than cutoff (ISO 8601, UTC) with ids from min_id to max_id, row_count of them, written to
    # the archive archive_name (sha256 of its rows file) before the delete. row_count and max_id are what is removed:
    # written with the first batch and moved on by every later one (a killed run: fewer than the archive holds).
    # via: retention (the daily run) or cli
    AUDIT_PURGE = ("audit.purge", event(
        _AU, "Audit rows purged", category_name=str, older_than_days=int, cutoff=str, row_count=int, min_id=int,
        max_id=int, archive_name=str, archive_sha256=str, via=str))
    # The log leaving the system as a file (GET /audit-logs/export): row_count rows in export_format; coverage "all"
    # (audit.view and audit.export: every row) or "limited" (the nodes where audit.view_scope and export.create are
    # both in effect; the row's scope is the lowest node holding them). new_values.filters: the filters as narrowed
    AUDIT_EXPORT = ("audit.export", event(
        _AU, "Audit log exported", export_format=str, row_count=int, coverage=str))


# Written whatever the switch of their category (owner, 2026-12-08 and 2026-12-10); whole events, never a condition on
# params. GET /audit-logs/events and the settings answer mark them, so the admin panel shows "cannot be switched off".
# - session.certificate_mismatch: the alert security.certificate_mismatch is published with this row and its rate
#   limit is a query on it (auth/service.py record_certificate_mismatch)
# - the grant events: every role_assignment.* and system_role_assignment.*
# - every event whose row is the only record of rows its write removes for good: role.delete (the role, its
#   permissions and assignments, copied into old_values), the assignment removals (grant events already),
#   role.permission_remove and role.update (rows of role_permissions), user.update (a change of the user type removes
#   the assignments it merges or drops; new_values holds their copies), migration.table_drop (the rows of a table a
#   migration drops; written raw by the migration, which no switch reaches, and marked here for the admin panel)
# - the two writes that widen rights like a grant (owner, 2026-12-10): role.permission_add (every holder of the role
#   gets the permission at once) and user.create (the new user's base roles)
# The data-out events (observation_report.export, user_certificate.export, media.share), auth.certificate_login and
# session.end follow their category. Always written is not never purged: the purge is by age (services/audit/retention.py).
ALWAYS_WRITTEN: FrozenSet[AuditEvent] = frozenset({
    AuditEvent.SESSION_CERTIFICATE_MISMATCH,
    AuditEvent.ROLE_ASSIGNMENT_CREATE, AuditEvent.ROLE_ASSIGNMENT_DELETE,
    AuditEvent.SYSTEM_ROLE_ASSIGNMENT_CREATE, AuditEvent.SYSTEM_ROLE_ASSIGNMENT_DELETE,
    AuditEvent.ROLE_DELETE, AuditEvent.ROLE_PERMISSION_REMOVE, AuditEvent.ROLE_UPDATE,
    AuditEvent.USER_UPDATE, AuditEvent.MIGRATION_TABLE_DROP,
    AuditEvent.ROLE_PERMISSION_ADD, AuditEvent.USER_CREATE,
})


def is_switchable(audit_event: "AuditEvent") -> bool:
    """The event stops being written when its category is switched off"""
    return audit_event.category in SWITCHABLE and audit_event not in ALWAYS_WRITTEN


# Served by the read API, never written by create_audit_log (migrations write legacy.migrate raw)
SERVED_ONLY: FrozenSet[AuditEvent] = frozenset({AuditEvent.LEGACY_UNKNOWN, AuditEvent.LEGACY_MIGRATE})


_EVENTS: Dict[str, AuditEvent] = {member.code: member for member in AuditEvent}


def audit_event(code: str) -> Optional[AuditEvent]:
    """The catalog event of a stored code, None for a code the catalog does not have"""
    return _EVENTS.get(code)
