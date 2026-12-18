from typing import AbstractSet, Dict, FrozenSet, List, Optional, Sequence, TypeVar, Union

from loguru import logger
from pydantic import BaseModel

from app.backend.auth.access_errors import access_denied
from app.backend.auth.context import AuthContext, UserScope, permission_name
from app.backend.auth.require import Require
from app.backend.auth.tree.scope import Node
from app.backend.enums.errors import AccessErrorCode
from app.backend.enums.general import ObservationStatus, Permissions, ScopeGroupKind
from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.models.user import User

M = TypeVar("M", bound=BaseModel)
# The filters of a list that name scope groups: any group (group_ids) and one per unit kind (corps_ids, brigade_ids)
UNIT_FILTERS = {f"{kind.value}_ids": kind for kind in ScopeGroupKind if kind is not ScopeGroupKind.GROUP}
SCOPE_GROUP_FILTERS = ("group_ids", *UNIT_FILTERS)
SCOPE_FILTERS = ("post_ids", *SCOPE_GROUP_FILTERS)
# The filters of a list of audit rows that name the workspace of a row (X-Workspace): a post and a group, exactly
WORKSPACE_POST_FILTER = "workspace_post_ids"
WORKSPACE_GROUP_FILTER = "workspace_group_ids"


class AccessControlService:
    """Data scope and ownership checks. All checks read the per-request AuthContext and never query the database.

    Permission at the post (authorization v2, spec section 5): require() on the route checks that the permission is
    held somewhere; the handler checks where it applies with the permission itself:
    - scope_for / resolve_scope_many: the posts a list covers (posts_with: None = every post)
    - check_post: one post (403 post_access_denied for *.view, post_write_denied otherwise). A change to the data of
      a post checks X.view there first, then the permission of the change, so a caller who cannot see the post
      learns nothing more than post_access_denied
    - check_covers: where a post is created or moved to (403 permission_required_for_action)
    - node_visible: a node of the scope tree the caller can see (the root, a group, a post), the one rule;
      node_named: a group a list of records may name (node_visible, or on one path with the records' view permission)
    - narrow_scope_filters (narrow_post_ids, narrow_group_ids): the scope filters of a list (post_ids, group_ids,
      corps_ids, brigade_ids; parent_ids of the scope group list) keep the ids within the caller's rights and drop the
      others silently; 403 filter_outside_scope only when a field has none inside (owner rule 2026-11-28). The lists
      using it: the data lists (observations, the report, media), posts, users, certificates, brigades, scope groups
      and the audit log. With placement recorded a unit is also within when the caller's history records it
      (recorded_units, read by the route: api/shared/helpers/scope/filters.py, the only part of the rule that
      reads the database)
    - check_user_view: one user record (the caller, or user.view covering the user by their home node:
      AuthContext.covers_user, the one definition: in effect at the home post, held at the home group or above it,
      at the root for a user without a home)
    - check_user_permission: what belongs to a user beyond the record (certificates): the permission covering the
      user the same way, for the user themselves too
    - archived_scope: include_deleted needs X.archive held anywhere; archived rows only where it is in effect
      (archived_user_scope for users: where user.archive covers them by their home node)
    - ownership: the owner, or X.manage_any in effect at the post of the row
    Grants on an archived post stop applying, grants inherited from a group or the root keep applying; writes to the
    data of an archived post answer 409 post_archived (api/shared/helpers/post_helper.py). There is no administrator
    exception: post records follow post.view, user records user.view, data the data permissions.
    """

    # ------------------------------------------------------- permission at the post
    @staticmethod
    def scope_for(auth: AuthContext, permission: Union[Permissions, str]) -> Optional[FrozenSet[int]]:
        """Post ids where the permission is in effect, to filter a list by. None means every post."""
        return auth.posts_with(permission)

    @staticmethod
    def scope_for_all(auth: AuthContext, *permissions: Union[Permissions, str]) -> Optional[FrozenSet[int]]:
        """Post ids where every one of the permissions is in effect (an export: the data read and the export right).
        None means every post."""
        scope: Optional[FrozenSet[int]] = None
        for permission in permissions:
            posts = auth.posts_with(permission)
            if posts is not None:
                scope = posts if scope is None else scope & posts
        return scope

    @staticmethod
    def resolve_scope_many(
            auth: AuthContext, permission: Union[Permissions, str], post_ids: Optional[Sequence[int]],
    ) -> Optional[FrozenSet[int]]:
        """Scope of a list whose post_ids were narrowed already (narrow_scope_filters): those posts, or the whole
        scope_for when none is asked for. Never wider than scope_for: an id outside it is left out here too (defense in
        depth, the narrowing dropped it already)"""
        scope = auth.posts_with(permission)
        if not post_ids:
            return scope
        asked = frozenset(post_ids)
        return asked if scope is None else asked & scope

    # ------------------------------------------------------- scope filters of lists
    @staticmethod
    def narrow_post_ids(
            auth: AuthContext, post_ids: Optional[Sequence[int]], *permissions: Union[Permissions, str],
            filter_name: str = "post_ids",
    ) -> Optional[List[int]]:
        """The owner rule of a post_ids filter (2026-11-28): the ids of known posts where every one of the permissions
        is in effect stay (in their order, once each), the others are dropped silently; none inside: 403
        filter_outside_scope, the same body whatever the ids (a foreign, unknown, 0 or negative id alike). None when
        nothing is asked for (None or empty)."""
        if not post_ids:
            return None
        allowed = [post_id for post_id in dict.fromkeys(post_ids)
                   if post_id in auth.tree.post_group
                   and all(auth.has_at_post(permission, post_id) for permission in permissions)]
        return AccessControlService._narrowed(auth, filter_name, post_ids, allowed, permissions)

    @staticmethod
    def narrow_group_ids(
            auth: AuthContext, group_ids: Optional[Sequence[int]], *records: Permissions, filter_name: str,
            recorded: AbstractSet[int] = frozenset(),
    ) -> Optional[List[int]]:
        """The owner rule of a group_ids / corps_ids / brigade_ids filter: the ids of known groups the caller may be
        told of stay (node_named with each of records, the view permissions of the listed rows: node_visible, or a
        group on one path with a node where they are held; or one of recorded, the units of placement recorded the
        caller's history holds), the others are dropped silently; none inside: 403 filter_outside_scope, the same
        body whatever the ids. A group of another kind than the field says stays (it matches nothing). None when
        nothing is asked for."""
        if not group_ids:
            return None
        allowed = [group_id for group_id in dict.fromkeys(group_ids)
                   if group_id in auth.tree.group_parent
                   and (group_id in recorded
                        or all(AccessControlService.node_named(auth, Node.group(group_id), record)
                               for record in records))]
        return AccessControlService._narrowed(auth, filter_name, group_ids, allowed, records)

    @staticmethod
    def _narrowed(auth: AuthContext, filter_name: str, asked: Sequence[int], allowed: List[int],
                  permissions: Sequence[Union[Permissions, str]]) -> List[int]:
        names = [permission_name(permission) for permission in permissions]
        if not allowed:
            logger.warning(f"User {auth.user.username} filtered by {filter_name} {list(asked)}, none within {names}")
            raise access_denied(AccessErrorCode.FILTER_OUTSIDE_SCOPE, required=Require.of(all=names), missing=names,
                                filter_name=filter_name)
        if len(allowed) < len(set(asked)):
            logger.info(f"User {auth.user.username}: {filter_name} narrowed from {list(asked)} to {allowed}")
        return allowed

    @staticmethod
    def refused_unit_ids(auth: AuthContext, params: BaseModel, *records: Permissions) -> List[int]:
        """The ids of the unit fields (corps_ids, brigade_ids) naming a known group of the field's kind that
        node_named refuses with one of records: the only ids the caller's history may still find within under
        placement recorded (helpers/scope/filters.narrow_data_filters). Distinct, in the order asked."""
        refused: Dict[int, None] = {}
        for field, kind in UNIT_FILTERS.items():
            for group_id in getattr(params, field, None) or ():
                if auth.tree.group_kind.get(group_id) == kind.value and not all(
                        AccessControlService.node_named(auth, Node.group(group_id), record) for record in records):
                    refused[group_id] = None
        return list(refused)

    @staticmethod
    def dropped_count(asked: BaseModel, narrowed: BaseModel) -> int:
        """The ids the owner rule dropped from the scope filters of a query model or a report body, every field
        together (distinct ids per field): asked before narrow_scope_filters, narrowed its result"""
        return sum(len(set(getattr(asked, field, None) or ())) - len(getattr(narrowed, field, None) or ())
                   for field in SCOPE_FILTERS)

    @staticmethod
    def narrow_scope_filters(auth: AuthContext, params: M, *, posts: Sequence[Union[Permissions, str]] = (),
                             records: Sequence[Permissions] = (), recorded_units: AbstractSet[int] = frozenset(),
                             workspace_filters: bool = False) -> M:
        """Every scope filter of a list's query model or report body through the owner rule: post_ids with
        narrow_post_ids (posts: the permissions of the rows, all in effect at the post), group_ids, corps_ids and
        brigade_ids with narrow_group_ids (records; recorded_units: the units of placement recorded the caller's
        history holds, within for the field of their kind). Each field stands alone (one wholly outside answers 403
        even when another is inside: dropping it would widen the list). Returns a copy with the narrowed lists (the
        same object when nothing was dropped), so the dropped ids reach neither the query nor anything that names the
        filters. Column-value filters (author user_ids, statuses) are no scope filters and never come here. workspace_filters (the audit log):
        workspace_post_ids and workspace_group_ids are narrowed like post_ids and group_ids of the same list, with the
        same rights, so a filter never locates a workspace the entries would not name."""
        update: Dict[str, List[int]] = {}
        if posts:
            asked = getattr(params, "post_ids", None)
            allowed = AccessControlService.narrow_post_ids(auth, asked, *posts)
            if allowed is not None and allowed != list(asked or ()):     # allowed: asked holds ids
                update["post_ids"] = allowed
        if workspace_filters and posts:
            asked = getattr(params, WORKSPACE_POST_FILTER, None)
            allowed = AccessControlService.narrow_post_ids(auth, asked, *posts, filter_name=WORKSPACE_POST_FILTER)
            if allowed is not None and allowed != list(asked or ()):
                update[WORKSPACE_POST_FILTER] = allowed
        if workspace_filters and records:
            asked = getattr(params, WORKSPACE_GROUP_FILTER, None)
            allowed = AccessControlService.narrow_group_ids(auth, asked, *records, filter_name=WORKSPACE_GROUP_FILTER)
            if allowed is not None and allowed != list(asked or ()):
                update[WORKSPACE_GROUP_FILTER] = allowed
        if records:
            for field in SCOPE_GROUP_FILTERS:
                asked = getattr(params, field, None)
                kind = UNIT_FILTERS.get(field)
                recorded = frozenset(unit_id for unit_id in recorded_units
                                     if kind is not None and auth.tree.group_kind.get(unit_id) == kind.value)
                allowed = AccessControlService.narrow_group_ids(auth, asked, *records, filter_name=field,
                                                                recorded=recorded)
                if allowed is not None and allowed != list(asked or ()):
                    update[field] = allowed
        return params.model_copy(update=update) if update else params

    @staticmethod
    def check_post(
            auth: AuthContext, permission: Union[Permissions, str], post_id: int, resource_type: str = "post",
    ) -> None:
        """The permission is in effect at the post, otherwise 403: no_post_assigned when it is in effect at no post
        at all (never held, or held only at groups without posts; a grant only on archived nodes is held nowhere and
        require() answers first), post_access_denied for a read permission (*.view, *.view_scope), post_write_denied
        for any other"""
        if auth.has_at_post(permission, post_id):
            return
        name = permission_name(permission)
        required = Require.of(all=[name])
        if auth.posts_with(permission) == frozenset():
            logger.warning(f"User {auth.user.username} holds {name} at no post, tried {resource_type} of post {post_id}")
            raise access_denied(AccessErrorCode.NO_POST_ASSIGNED, required=required, missing=[name])
        logger.warning(f"User {auth.user.username} lacks {name} at post {post_id} ({resource_type})")
        if name.endswith((".view", ".view_scope")):
            raise access_denied(AccessErrorCode.POST_ACCESS_DENIED, required=required, missing=[name],
                                resource_type=resource_type, post_id=post_id)
        raise access_denied(AccessErrorCode.POST_WRITE_DENIED, required=required, missing=[name],
                            post_id=post_id, resource_type=resource_type)

    @staticmethod
    def check_covers(auth: AuthContext, permission: Union[Permissions, str], node: Node, action: str) -> None:
        """The node (where a post is created or moved to) lies inside a subtree where the permission is held,
        otherwise 403 permission_required_for_action"""
        if auth.covers(permission, node):
            return
        name = permission_name(permission)
        logger.warning(f"User {auth.user.username} lacks {name} at {node.key} for {action}")
        raise access_denied(
            AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION,
            required=Require.of(all=[name]),
            missing=[name],
            permission=name,
            action=action,
        )

    @staticmethod
    def node_visible(auth: AuthContext, node: Node) -> bool:
        """The caller sees this node of the scope tree, the rule of the reads of nodes: a group inside a subtree where
        scope_group.view is held (GET /scope-groups/{id}), a post where post.view is in effect (GET /posts/{id}), the
        root always (its name is the application's). Archived or not is a state of the node, not of its visibility."""
        if node.kind == "group":
            return auth.covers(Permissions.SCOPE_GROUP_VIEW, node)
        if node.kind == "post":
            return auth.has_at_post(Permissions.POST_VIEW, node.entity_id)
        return True

    @staticmethod
    def node_named(auth: AuthContext, node: Node, records: Permissions = Permissions.USER_VIEW) -> bool:
        """The caller may be told the name of this node in a list of records (users by default; posts with records
        post.view): node_visible, or a group on one path with a node where the view permission of the records is held.
        The records the caller reads already name those units (a user's brigade and corps; a post's group, corps and
        brigade), so a unit of the caller's own stays named and filterable, and a foreign one stays hidden. Only for
        such lists: reading a group itself stays node_visible."""
        if node.kind == "group" and auth.on_path(records, node):
            return True
        return AccessControlService.node_visible(auth, node)

    @staticmethod
    def check_user_view(auth: AuthContext, target: User) -> None:
        """A user record (and what belongs to it: sessions, assignments) is visible to the user itself and to
        callers with user.view covering the user by their home node (AuthContext.covers_user: in effect at the home
        post, held at the home group or above it, at the root for a user without a home), otherwise 403
        user_self_only"""
        if target.id == auth.user.id or auth.covers_user(Permissions.USER_VIEW, target):
            return
        logger.warning(f"User {auth.user.username} tried to view user {target.id} outside of scope")
        raise access_denied(AccessErrorCode.USER_SELF_ONLY)

    @staticmethod
    def check_user_permission(auth: AuthContext, permission: Union[Permissions, str], target: User) -> None:
        """The permission covers the user by their home node (AuthContext.covers_user: the home post, the home group
        or above it, the root for a user without a home), otherwise 403 permission_denied: what belongs to a user record beyond the record itself (the user's certificates follow
        certificate.view), the user themselves included"""
        if auth.covers_user(permission, target):
            return
        name = permission_name(permission)
        logger.warning(f"User {auth.user.username} lacks {name} for user {target.id}")
        raise access_denied(AccessErrorCode.PERMISSION_DENIED, required=Require.of(all=[name]), missing=[name])

    @staticmethod
    def archived_scope(auth: AuthContext, params: BaseModel, permission: Permissions) -> Optional[FrozenSet[int]]:
        """include_deleted needs the X.archive permission held anywhere (check_include_deleted); archived rows are
        then shown only in the posts where it is in effect. None means no restriction; without include_deleted no
        archived row is shown anywhere (an empty set)."""
        if not getattr(params, "include_deleted", False):
            return frozenset()
        AccessControlService.check_include_deleted(auth, params, permission)
        return auth.posts_with(permission)

    @staticmethod
    def archived_user_scope(auth: AuthContext, params: BaseModel) -> UserScope:
        """archived_scope for users: include_deleted needs user.archive held anywhere (check_include_deleted);
        archived users are then shown only where user.archive covers them by their home node
        (AuthContext.user_scope: held at the root, every archived user). Without include_deleted no archived user is
        shown anywhere (an empty scope)."""
        if not getattr(params, "include_deleted", False):
            return UserScope()
        AccessControlService.check_include_deleted(auth, params, Permissions.USER_ARCHIVE)
        return auth.user_scope(Permissions.USER_ARCHIVE)

    @staticmethod
    def archived_group_scope(auth: AuthContext, params: BaseModel, permission: Permissions) -> Optional[FrozenSet[int]]:
        """archived_scope for scope groups: include_deleted needs the permission held anywhere
        (check_include_deleted); archived groups are then shown only inside the subtrees where it is in effect
        (groups_with). None means no restriction (held at the root); without include_deleted no archived group is
        shown anywhere (an empty set)."""
        if not getattr(params, "include_deleted", False):
            return frozenset()
        AccessControlService.check_include_deleted(auth, params, permission)
        return auth.groups_with(permission)

    # ------------------------------------------------------------ permissions
    @staticmethod
    def check_permission(auth: AuthContext, permission: Permissions, action: str) -> None:
        """Explicit permission check inside a handler (for optional request features such as include_deleted):
        the permission is held somewhere, like require()"""
        if auth.has_anywhere(permission):
            return
        logger.warning(f"User {auth.user.username} lacks {permission.value} for {action}")
        raise access_denied(
            AccessErrorCode.PERMISSION_REQUIRED_FOR_ACTION,
            required=Require.of(all=[permission]),
            missing=[permission.value],
            permission=permission.value,
            action=action,
        )

    @staticmethod
    def check_include_deleted(auth: AuthContext, params: BaseModel, permission: Permissions) -> None:
        """include_deleted (archived rows too) on a list or search requires the matching X.archive permission."""
        if getattr(params, "include_deleted", False):
            AccessControlService.check_permission(auth, permission, "include_deleted")

    # -------------------------------------------------------------- ownership
    @staticmethod
    def check_observation_ownership(auth: AuthContext, observation: Observation) -> None:
        """Owner, or observation.manage_any in effect at the observation's post"""
        if observation.user_id == auth.user.id or auth.has_at_post(Permissions.OBSERVATION_MANAGE_ANY, observation.post_id):
            return
        logger.warning(f"User {auth.user.username} is not the owner of observation {observation.id}")
        raise access_denied(
            AccessErrorCode.OBSERVATION_NOT_OWNER,
            required=Require.of(all=[Permissions.OBSERVATION_MANAGE_ANY]),
            missing=[Permissions.OBSERVATION_MANAGE_ANY.value],
        )

    @staticmethod
    def check_media_ownership(auth: AuthContext, media_file: MediaFile, observation: Optional[Observation]) -> None:
        """media.manage_any in effect at the post of the media's observation (at the root for media without an
        observation) bypasses everything. Otherwise the observation must be active (when attached) and the caller
        must be the uploader."""
        if observation is None:
            manages = auth.has_at_root(Permissions.MEDIA_MANAGE_ANY)
        else:
            manages = auth.has_at_post(Permissions.MEDIA_MANAGE_ANY, observation.post_id)
        if manages:
            return
        if observation is not None and observation.status != ObservationStatus.ACTIVE.value:
            logger.warning(f"User {auth.user.username} tried to archive/restore media {media_file.id} of a non-active observation")
            raise access_denied(
                AccessErrorCode.OBSERVATION_NOT_ACTIVE,
                required=Require.of(all=[Permissions.MEDIA_MANAGE_ANY]),
                missing=[Permissions.MEDIA_MANAGE_ANY.value],
                observation_status=observation.status,
            )
        if media_file.user_id != auth.user.id:
            logger.warning(f"User {auth.user.username} is not the uploader of media {media_file.id}")
            raise access_denied(
                AccessErrorCode.MEDIA_NOT_OWNER,
                required=Require.of(all=[Permissions.MEDIA_MANAGE_ANY]),
                missing=[Permissions.MEDIA_MANAGE_ANY.value],
            )
