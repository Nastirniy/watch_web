"""
UserFilterService - Filter service for User entity
"""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, List, Literal, Optional, Union

from pydantic import BaseModel
from sqlalchemy import and_, false, or_
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select

from app.backend.auth.context import UserScope
from app.backend.auth.session.presence import online_user_ids_select
from app.backend.enums.general import UserType
from app.backend.filters.simple_engine import ListCriteria, SimpleFilterEngine
from app.backend.models.post import Post
from app.backend.models.role import Role
from app.backend.models.role_assignment import RoleAssignment
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.system_role_assignment import SystemRoleAssignment
from app.backend.models.user import User
from app.backend.services.scope.units import UnitNodes
from app.backend.utils.columns import QueryT, not_archived


def home_in(scope: UserScope) -> Optional[ColumnElement[bool]]:
    """The one SQL form of "the users a UserScope covers" (AuthContext.user_scope; the lists of users and of their
    certificates, the statistics, the home side of the unit filters): the home post is one of scope.posts, or the
    user has no home post and the home group is one of scope.groups (bad data with both: the post wins, as in
    auth/tree/scope.home_node). A None part is every home post / every home group; both None: no condition at all (None),
    every user, users without a home included. Both parts empty: no user (false)."""
    if scope.posts is None and scope.groups is None:
        return None
    post_id, home_group_id = col(User.post_id), col(User.home_group_id)
    parts: List[ColumnElement[bool]] = []
    if scope.posts is None:
        parts.append(post_id.is_not(None))
    elif scope.posts:
        parts.append(post_id.in_(sorted(scope.posts)))
    if scope.groups is None:
        parts.append(and_(post_id.is_(None), home_group_id.is_not(None)))
    elif scope.groups:
        parts.append(and_(post_id.is_(None), home_group_id.in_(sorted(scope.groups))))
    return or_(*parts) if parts else false()


@dataclass(frozen=True, kw_only=True)
class UserCriteria(ListCriteria):
    """What UserFilterService filters by; each API version converts its query model into it"""
    id: Optional[int] = None
    username: Optional[str] = None
    username_contains: Optional[str] = None
    username_alias: Optional[str] = None
    username_alias_contains: Optional[str] = None
    # The route narrows these (AccessControlService.narrow_scope_filters) and turns them into UnitNodes
    # (services/scope/units.py membership_nodes)
    post_ids: Optional[List[int]] = None
    group_ids: Optional[List[int]] = None
    corps_ids: Optional[List[int]] = None
    brigade_ids: Optional[List[int]] = None
    membership: Literal["any", "home", "assigned"] = "any"    # how the unit fields match
    role_ids: Optional[List[int]] = None
    user_type: Optional[UserType] = None
    is_active: Optional[bool] = None
    is_online: Optional[bool] = None
    created_at_from: Optional[datetime] = None
    created_at_to: Optional[datetime] = None
    last_login_from: Optional[datetime] = None
    last_login_to: Optional[datetime] = None
    last_activity_from: Optional[datetime] = None
    last_activity_to: Optional[datetime] = None
    include_deleted: bool = False


class UserFilterService(SimpleFilterEngine[UserCriteria]):
    """Filter service for User entity"""

    MODEL = User
    CRITERIA = UserCriteria
    SORTABLE_FIELDS: ClassVar[List[str]] = ["id", "username", "username_alias", "created_at", "updated_at", "last_login_at", "is_active", "last_activity_at"]

    @classmethod
    def _apply_scope(
        cls,
        query: QueryT,
        params: UserCriteria,
        scope: Optional[UserScope],
        archived: Optional[UserScope],
        caller_id: Optional[int],
    ) -> QueryT:
        """Archived users only on include_deleted and only where user.archive covers them (archived: by home node;
        None: every archived user); scope limits to the users user.view covers by their home node (home_in; None:
        every user, users without a home included), caller_id is listed whatever its home"""
        if not params.include_deleted:
            query = query.where(not_archived(User))
        elif archived is not None:
            shown = home_in(archived)
            if shown is not None:
                query = query.where(or_(not_archived(User), shown))
        in_scope = home_in(scope) if scope is not None else None
        if in_scope is not None:
            query = query.where(or_(in_scope, col(User.id) == caller_id) if caller_id is not None else in_scope)
        return query

    @classmethod
    def _apply_membership(cls, query: QueryT, params: UserCriteria, unit_nodes: Optional[UnitNodes],
                          assigned_nodes: Optional[UnitNodes]) -> QueryT:
        """post_ids / group_ids / corps_ids / brigade_ids (both nodes None: not asked for). unit_nodes is the home
        side (the home node is one of its posts or groups: home_in), assigned_nodes the assigned side, live nodes the
        caller may name only
        (membership_nodes(live_only=True, named=...)):
        a user with a role assignment at one of its posts or groups, the role not archived. IN (subquery) lists a user
        once. The caller's access (_apply_scope) is a separate condition: this one narrows, never widens."""
        if unit_nodes is None and assigned_nodes is None:
            return query
        home: ColumnElement[bool] = false()
        if unit_nodes is not None:
            at_nodes = home_in(UserScope(posts=unit_nodes.posts, groups=unit_nodes.groups))
            if at_nodes is not None:        # never None: both parts are sets
                home = at_nodes
        attached = []
        if assigned_nodes is not None:
            if assigned_nodes.posts:
                attached.append(col(RoleAssignment.scope_post_id).in_(sorted(assigned_nodes.posts)))
            if assigned_nodes.groups:
                attached.append(col(RoleAssignment.scope_group_id).in_(sorted(assigned_nodes.groups)))
        assigned = col(User.id).in_(
            select(RoleAssignment.user_id).join(Role, col(Role.id) == col(RoleAssignment.role_id))
            .where(not_archived(Role), or_(*attached))
        ) if attached else false()
        if params.membership == "home":
            return query.where(home)
        if params.membership == "assigned":
            return query.where(assigned)
        if params.membership != "any":
            raise ValueError(f"unknown membership {params.membership!r}")
        return query.where(or_(home, assigned))

    @classmethod
    def _apply_user_type(cls, query: QueryT, params: UserCriteria) -> QueryT:
        """users.user_type holds the value of the enum (a plain string column)"""
        return cls._apply_exact(query, col(User.user_type), params.user_type.value if params.user_type else None)

    @classmethod
    def _apply_roles(cls, query: QueryT, params: UserCriteria) -> QueryT:
        """role_ids: users holding any of the roles, the role not archived, through a tree assignment at a node that is
        not archived (the root, or a post or group whose own row is not archived) or through a system assignment. A
        condition of its own, never "the role at the node" of the unit fields; unknown or archived roles match
        nothing."""
        if not params.role_ids:
            return query
        live_roles = select(Role.id).where(col(Role.id).in_(sorted(set(params.role_ids))), not_archived(Role))
        live_posts = select(Post.id).where(not_archived(Post))
        live_groups = select(ScopeGroup.id).where(not_archived(ScopeGroup))
        scope_post_id, scope_group_id = col(RoleAssignment.scope_post_id), col(RoleAssignment.scope_group_id)
        tree_holders = select(RoleAssignment.user_id).where(
            col(RoleAssignment.role_id).in_(live_roles),
            or_(scope_post_id.is_(None), scope_post_id.in_(live_posts)),
            or_(scope_group_id.is_(None), scope_group_id.in_(live_groups)),
        )
        system_holders = select(SystemRoleAssignment.user_id).where(col(SystemRoleAssignment.role_id).in_(live_roles))
        return query.where(or_(col(User.id).in_(tree_holders), col(User.id).in_(system_holders)))

    @classmethod
    def _apply_conditions(
        cls,
        query: QueryT,
        params: UserCriteria,
        scope: Optional[UserScope],
        archived: Optional[UserScope],
        caller_id: Optional[int],
        unit_nodes: Optional[UnitNodes],
        assigned_nodes: Optional[UnitNodes],
    ) -> QueryT:
        """Every condition of UserCriteria: the list and its count select the same rows"""
        # Archive state and access control
        query = cls._apply_scope(query, params, scope, archived, caller_id)

        # ID, unit and role filters
        query = cls._apply_exact(query, col(User.id), params.id)
        query = cls._apply_membership(query, params, unit_nodes, assigned_nodes)
        query = cls._apply_roles(query, params)

        # Username filters
        query = cls._apply_exact(query, col(User.username), params.username)
        query = cls._apply_contains(query, col(User.username), params.username_contains)
        query = cls._apply_exact(query, col(User.username_alias), params.username_alias)
        query = cls._apply_contains(query, col(User.username_alias), params.username_alias_contains)

        # Status
        query = cls._apply_user_type(query, params)
        query = cls._apply_exact(query, col(User.is_active), params.is_active)
        if params.is_online is not None:
            online_ids = online_user_ids_select()
            query = query.where(col(User.id).in_(online_ids) if params.is_online else ~col(User.id).in_(online_ids))

        # Date ranges (bounds inclusive)
        query = cls._apply_range(query, col(User.created_at), params.created_at_from, params.created_at_to)
        query = cls._apply_range(query, col(User.last_login_at), params.last_login_from, params.last_login_to)
        query = cls._apply_range(query, col(User.last_activity_at), params.last_activity_from, params.last_activity_to)
        return query

    @classmethod
    def apply_filters(
        cls,
        query: QueryT,
        params: Union[UserCriteria, BaseModel],
        scope: Optional[UserScope] = None,
        archived: Optional[UserScope] = None,
        caller_id: Optional[int] = None,
        *,
        unit_nodes: Optional[UnitNodes],
        assigned_nodes: Optional[UnitNodes],
    ) -> QueryT:
        """Apply all filters from UserCriteria (scope and archived: _apply_scope, the caller's
        AuthContext.user_scope of user.view and AccessControlService.archived_user_scope); unit_nodes /
        assigned_nodes: the nodes of post_ids, group_ids, corps_ids and brigade_ids for the home side and the
        assigned side (both None: no unit filter)"""
        params = cls.criteria(params)
        query = cls._apply_conditions(query, params, scope, archived, caller_id, unit_nodes, assigned_nodes)

        # Sorting & pagination
        query = cls._apply_sorting(query, params)
        query = cls._apply_pagination(query, params)

        return query

    @classmethod
    def apply_filters_for_count(
        cls,
        query: QueryT,
        params: Union[UserCriteria, BaseModel],
        scope: Optional[UserScope] = None,
        archived: Optional[UserScope] = None,
        caller_id: Optional[int] = None,
        *,
        unit_nodes: Optional[UnitNodes],
        assigned_nodes: Optional[UnitNodes],
    ) -> QueryT:
        """Apply filters without pagination"""
        params = cls.criteria(params)
        return cls._apply_conditions(query, params, scope, archived, caller_id, unit_nodes, assigned_nodes)
