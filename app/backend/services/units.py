"""Units of the organisation (corps, brigades: scope groups of a unit kind): what a post or an observation belongs to.

The units of a post come from the scope tree every request loads (ScopeTree.units_of_post); the units of an
observation are the observation_units rows written at its create, from the database (current_units_of_group).
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple, overload

from pydantic import BaseModel
from sqlalchemy import Integer, and_, delete, exists, false, literal, or_, union_all
from sqlalchemy.sql.elements import ColumnElement, SQLCoreOperations
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import Select

from app.backend.auth.context import AuthContext
from app.backend.auth.scope import Node, ScopeTree
from app.backend.enums.general import Permissions, ScopeGroupKind, UnitPlacement
from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.models.observation_unit import ObservationUnit
from app.backend.models.scope_group import ScopeGroup
from app.backend.services.scope_groups import UNIT_KINDS
from app.backend.utils.columns import Archivable, not_archived, select_row, union_rows


async def delete_observation_units(session: AsyncSession, observation_ids: Iterable[int]) -> int:
    """Remove the unit rows of these observations (a physical removal of observations, in its transaction; no route
    removes observations today). Returns the number of rows removed; the caller commits."""
    ids = sorted(set(observation_ids))
    if not ids:
        return 0
    result = await session.exec(delete(ObservationUnit).where(col(ObservationUnit.observation_id).in_(ids)))
    return result.rowcount


def post_units(tree: ScopeTree, group_id: Optional[int]) -> Dict[str, int]:
    """The units a post in this group sits in now (unit kind -> group id); {} directly under the root. Read through
    the post's group, not the post: a post created or moved in this request is right with the tree it loaded."""
    return tree.units_of_group(group_id) if group_id is not None else {}


async def current_units_of_group(session: AsyncSession, group_id: Optional[int]) -> Dict[str, int]:
    """The units a group is in or above, as the database holds them now (unit kind -> group id): what
    ScopeTree.units_of_group gives for the same state, read with plain selects up the parent_id chain (archived
    groups count; a plain group is skipped; a group seen twice or a missing one ends the chain). For the writes that
    record units: the tree of the request may be older than the lock the write holds."""
    chain: List[Tuple[int, str]] = []
    seen = set()
    while group_id is not None and group_id not in seen:
        seen.add(group_id)
        row = (await session.exec(select(ScopeGroup.parent_id, ScopeGroup.kind).where(col(ScopeGroup.id) == group_id))).first()
        if row is None:
            break
        chain.append((group_id, row[1]))
        group_id = row[0]
    return {kind: unit_id for unit_id, kind in reversed(chain) if kind != ScopeGroupKind.GROUP.value}


async def unit_names(session: AsyncSession, group_ids: Iterable[int]) -> Dict[int, str]:
    """group id -> its name today (one query)"""
    ids = sorted(set(group_ids))
    if not ids:
        return {}
    rows = await session.exec(select(ScopeGroup.id, ScopeGroup.name).where(col(ScopeGroup.id).in_(ids)))
    return {group_id: name for group_id, name in rows.all()}


async def post_unit_names(session: AsyncSession, tree: ScopeTree, group_ids: Iterable[Optional[int]]) -> Dict[int, str]:
    """The names of every unit above posts in these groups (one query for a page of posts)"""
    return await unit_names(session, (unit_id for group_id in set(group_ids)
                                      for unit_id in post_units(tree, group_id).values()))


def coverage_units(tree: ScopeTree, post_ids: FrozenSet[int]) -> List[int]:
    """The lowest unit of each of these posts (its brigade, else its corps), distinct, by id; a post outside any
    unit adds nothing. Units of posts the caller reads, as the unit columns of post responses name them."""
    lowest = set()
    for post_id in post_ids:
        found = tree.units_of_post(post_id)
        for kind in reversed(UNIT_KINDS):       # the lowest level first
            if kind.value in found:
                lowest.add(found[kind.value])
                break
    return sorted(lowest)


def is_unit(tree: ScopeTree, kind: ScopeGroupKind, unit_id: int) -> bool:
    """The one check of a unit's kind: unit_id is a group of this kind (a plain group, another kind or an unknown id
    is not)"""
    return tree.group_kind.get(unit_id) == ScopeGroupKind(kind).value


@overload
def unit_post_ids(tree: ScopeTree, kind: ScopeGroupKind, unit_id: int) -> FrozenSet[int]: ...
@overload
def unit_post_ids(tree: ScopeTree, kind: ScopeGroupKind, unit_id: None) -> None: ...
@overload
def unit_post_ids(tree: ScopeTree, kind: ScopeGroupKind, unit_id: Optional[int]) -> Optional[FrozenSet[int]]: ...
def unit_post_ids(tree: ScopeTree, kind: ScopeGroupKind, unit_id: Optional[int]) -> Optional[FrozenSet[int]]:
    """The posts under the unit now (archived ones included; the list's own archive rules apply), None without a
    unit; an id of another kind, a plain group or an unknown id: no post"""
    if unit_id is None:
        return None
    if not is_unit(tree, kind, unit_id):
        return frozenset()
    return tree.posts_under(Node.group(unit_id))


def post_filter_of(tree: ScopeTree, params: BaseModel) -> Optional[FrozenSet[int]]:
    """The posts of the group_ids / corps_ids / brigade_ids fields of a posts query model, None when none is given:
    at or below any of the groups (any kind), in any of the corps, in any of the brigades, every field given holding
    (the intersection). An unknown id, or a unit id of another kind, matches no post (the routes drop ids outside the
    caller's rights first: AccessControlService.narrow_scope_filters). A restriction of its own next to the caller's
    access: it narrows, never widens."""
    asked: List[FrozenSet[int]] = []
    group_ids = getattr(params, "group_ids", None)
    if group_ids:
        asked.append(frozenset().union(*(tree.posts_under(Node.group(group_id)) for group_id in set(group_ids))))
    for kind, unit_ids in asked_unit_ids(params).items():
        if unit_ids:
            asked.append(frozenset().union(*(unit_post_ids(tree, kind, unit_id) for unit_id in set(unit_ids))))
    if not asked:
        return None
    return frozenset.intersection(*asked)


@dataclass(frozen=True)
class UnitNodes:
    """The nodes a unit filter of a user list matches: users attached to any of these posts or groups"""
    posts: FrozenSet[int]
    groups: FrozenSet[int]


def membership_nodes(tree: ScopeTree, params: BaseModel, live_only: bool = False,
                     named: Optional[Callable[[Node], bool]] = None) -> Optional[UnitNodes]:
    """The nodes of the post_ids / group_ids / corps_ids / brigade_ids fields of a user query model (any of the ids
    of a field; every field given holding: the intersection), None when none is given. post_ids: those posts; a group
    (any kind): the posts and groups at or below it; a unit: the same for a group of the field's kind (an id of
    another kind or unknown: nothing). live_only leaves out archived posts and groups (an assignment on one applies
    nowhere). named keeps only the nodes it accepts: the assigned side passes the rule of the assignment answers
    (AccessControlService.node_named, as as_seen_by), so a filter by an ancestor never locates an assignment at a node
    those answers hide. The routes drop ids outside the caller's rights first (AccessControlService.narrow_scope_filters)."""
    asked: List[Tuple[FrozenSet[int], FrozenSet[int]]] = []
    post_ids = getattr(params, "post_ids", None)
    if post_ids:
        asked.append((frozenset(post_ids), frozenset()))
    group_ids = getattr(params, "group_ids", None)
    if group_ids:
        nodes = [Node.group(group_id) for group_id in set(group_ids)]
        asked.append((frozenset().union(*(tree.posts_under(node) for node in nodes)),
                      frozenset().union(*(tree.groups_under(node) for node in nodes))))
    for kind, unit_ids in asked_unit_ids(params).items():
        if unit_ids:
            units = _units_of_kind(tree, kind, set(unit_ids))
            asked.append((frozenset().union(*(tree.posts_under(Node.group(unit_id)) for unit_id in units)),
                          frozenset().union(*(tree.groups_under(Node.group(unit_id)) for unit_id in units))))
    if not asked:
        return None
    posts = frozenset.intersection(*(posts for posts, _groups in asked))
    groups = frozenset.intersection(*(groups for _posts, groups in asked))
    if live_only:
        posts, groups = posts - tree.archived_posts, groups - tree.archived_groups
    if named is not None:
        posts = frozenset(post_id for post_id in posts if named(Node.post(post_id)))
        groups = frozenset(group_id for group_id in groups if named(Node.group(group_id)))
    return UnitNodes(posts=posts, groups=groups)


def unit_counts(auth: AuthContext, unit_id: int, viewable: Optional[FrozenSet[int]]) -> Tuple[int, int]:
    """(active units directly inside it the caller sees (scope_group.view), active posts at any depth below it with
    post.view in effect): the brigade_count and post_count of a unit answer, from the request's tree. viewable is
    auth.posts_with(Permissions.POST_VIEW) (None: every post), read once per response by the caller"""
    tree = auth.tree
    children = sum(
        1 for group_id, parent_id in tree.group_parent.items()
        if parent_id == unit_id and tree.group_kind.get(group_id) not in (None, ScopeGroupKind.GROUP.value)
        and group_id not in tree.archived_groups and auth.covers(Permissions.SCOPE_GROUP_VIEW, Node.group(group_id))
    )
    posts = sum(
        1 for post_id in tree.posts_under(Node.group(unit_id))
        if post_id not in tree.archived_posts and (viewable is None or post_id in viewable)
    )
    return children, posts


def posts_within(tree: ScopeTree, kind: ScopeGroupKind, unit_id: int, params: BaseModel) -> FrozenSet[int]:
    """The posts of a unit's posts list (GET /corps/{id}/posts): under the unit, narrowed by the group fields of the
    query model (post_filter_of: a group, corps or brigade elsewhere gives nothing)"""
    under = unit_post_ids(tree, kind, unit_id)
    asked = post_filter_of(tree, params)
    return under if asked is None else under & asked


def observation_unit_rows(units: Mapping[str, int], observation_id: int, created_at: datetime) -> List[ObservationUnit]:
    """The observation_units rows of a new observation: one per unit above its post (current_units_of_group of the
    post's group, read after the post lock)"""
    return [ObservationUnit(observation_id=observation_id, group_id=unit_id, created_at=created_at)
            for unit_id in units.values()]


async def recorded_units(session: AsyncSession, observation_ids: Iterable[int]) -> Dict[int, Dict[str, Tuple[int, str]]]:
    """observation id -> unit kind -> (group id, today's name) of the units recorded at its create (one query)"""
    ids = sorted(set(observation_ids))
    if not ids:
        return {}
    rows = await session.exec(
        select(ObservationUnit.observation_id, ScopeGroup.kind, ScopeGroup.id, ScopeGroup.name)
        .join(ScopeGroup, col(ScopeGroup.id) == col(ObservationUnit.group_id))
        .where(col(ObservationUnit.observation_id).in_(ids))
    )
    units: Dict[int, Dict[str, Tuple[int, str]]] = {}
    for observation_id, kind, group_id, name in rows.all():
        units.setdefault(observation_id, {})[kind] = (group_id, name)
    return units


@dataclass(frozen=True)
class MediaShown:
    """The media rows a media list shows (recorded_units_within for media lists): live, or archived at a post of
    archived_post_ids (the media.archive scope of include_deleted: an empty set without it, None everywhere)"""
    archived_post_ids: Optional[FrozenSet[int]]


def _shown(rows: Optional[FrozenSet[int]], model: type[Archivable],
           post_column: SQLCoreOperations[Optional[int]]) -> Optional[ColumnElement[bool]]:
    """Live rows of model, or archived at a post of rows (an empty set: live only; None: no condition)"""
    if rows is None:
        return None
    live = not_archived(model)
    return or_(live, post_column.in_(sorted(rows))) if rows else live


def _recorded_on_shown(unit_id: int, post_scope: Optional[FrozenSet[int]], archived_post_ids: Optional[FrozenSet[int]],
                       media: Optional[MediaShown]) -> Select[Tuple[int]]:
    """SELECT unit_id WHERE EXISTS (an observation_units row of the unit on an observation the list could show)"""
    rows = (select(ObservationUnit.observation_id)
            .join(Observation, col(Observation.id) == col(ObservationUnit.observation_id))
            .where(col(ObservationUnit.group_id) == unit_id))
    if post_scope is not None:
        rows = rows.where(col(Observation.post_id).in_(sorted(post_scope)))
    observations = _shown(archived_post_ids, Observation, col(Observation.post_id))
    if observations is not None:
        rows = rows.where(observations)
    if media is not None:
        files = select(MediaFile.id).where(col(MediaFile.observation_id) == col(Observation.id))
        shown = _shown(media.archived_post_ids, MediaFile, col(Observation.post_id))
        if shown is not None:
            files = files.where(shown)
        rows = rows.where(exists(files))
    # rows whether alone or in the UNION ALL (recorded_units_within reads row[0])
    return select_row(literal(unit_id, Integer).label("group_id")).where(exists(rows))


async def recorded_units_within(session: AsyncSession, unit_ids: Iterable[int], post_scope: Optional[FrozenSet[int]],
                                archived_post_ids: Optional[FrozenSet[int]],
                                media: Optional[MediaShown] = None) -> FrozenSet[int]:
    """The ids among unit_ids recorded (observation_units) on an observation a list could show: of a post in
    post_scope (None: every post), live, or archived at a post of archived_post_ids (the archived scope of the list:
    an empty set without include_deleted, None everywhere); for a media list (media) only an observation with a media
    row that list shows. The owner rule of placement recorded asks it only for the ids the current tree refuses, a
    few. One round trip: per id a SELECT of the id WHERE EXISTS(...), joined by UNION ALL; each EXISTS stops at the
    first row that qualifies. The rows of a unit are found by the leading column of the primary key of
    observation_units (group_id, created_at, observation_id), each joined to its observation by primary key (and,
    for media, its files by the observation_id index of media_files); a unit with many rows none of which qualifies
    (a large foreign unit) is read in full. Not measured on MariaDB yet."""
    query = recorded_units_query(unit_ids, post_scope, archived_post_ids, media)
    if query is None:
        return frozenset()
    return frozenset(row[0] for row in (await session.exec(query)).all())


def recorded_units_query(unit_ids: Iterable[int], post_scope: Optional[FrozenSet[int]],
                         archived_post_ids: Optional[FrozenSet[int]],
                         media: Optional[MediaShown] = None) -> Optional[Select[Any]]:
    """The statement of recorded_units_within (None when nothing can qualify): per id SELECT id WHERE EXISTS(...),
    UNION ALL of them (read as one select: union_rows)"""
    ids = sorted(set(unit_ids))
    if not ids or (post_scope is not None and not post_scope):
        return None
    selects = [_recorded_on_shown(unit_id, post_scope, archived_post_ids, media) for unit_id in ids]
    return selects[0] if len(selects) == 1 else union_rows(union_all(*selects))


def observation_unit_condition(tree: ScopeTree, kind: ScopeGroupKind, unit_id: int,
                               placement: UnitPlacement) -> ColumnElement[bool]:
    """Observations of a unit. recorded: the unit stored at the observation's create (observation_units); current: its
    post is under the unit now and not archived (a post that left the unit, or was archived, no longer counts there).
    An id of another kind or unknown: no observation. The caller's access is a separate condition: this one narrows,
    never widens. The AND of one condition, as observation_units_any builds it (the same SQL: an AND around false()
    keeps it from absorbing the caller's other conditions)."""
    return and_(_kind_condition(tree, kind, [unit_id], placement))


def _units_of_kind(tree: ScopeTree, kind: ScopeGroupKind, unit_ids: Iterable[int]) -> List[int]:
    return sorted({unit_id for unit_id in unit_ids if tree.group_kind.get(unit_id) == ScopeGroupKind(kind).value})


def recorded_in(units: List[int], created_from: Optional[datetime] = None,
                created_to: Optional[datetime] = None) -> ColumnElement:
    """Observations recorded in any of these units; with a period, only those created in it (the subquery then reads
    a range of the primary key (group_id, created_at, observation_id) of observation_units)"""
    rows = select(ObservationUnit.observation_id).where(col(ObservationUnit.group_id).in_(units))
    if created_from is not None:
        rows = rows.where(col(ObservationUnit.created_at) >= created_from)
    if created_to is not None:
        rows = rows.where(col(ObservationUnit.created_at) <= created_to)
    return col(Observation.id).in_(rows)


def asked_unit_ids(params: object) -> Dict[ScopeGroupKind, Optional[List[int]]]:
    """The <kind>_ids fields of a query model, a report body or criteria (corps_ids, brigade_ids: one per
    UNIT_KINDS, read by name), the argument of observation_units_any and unit_ids_of_kind"""
    return {kind: getattr(params, f"{kind.value}_ids", None) for kind in UNIT_KINDS}


def observation_units_any(tree: ScopeTree, unit_ids: Mapping[ScopeGroupKind, Optional[Iterable[int]]],
                          placement: UnitPlacement) -> Optional[ColumnElement]:
    """Observations of any of the units of a kind (corps_ids: one of these corps), every kind given holding (and
    one of these brigades); None when no unit is asked for"""
    per_kind = [_kind_condition(tree, kind, ids, placement) for kind, ids in unit_ids.items() if ids]
    return and_(*per_kind) if per_kind else None


def _kind_condition(tree: ScopeTree, kind: ScopeGroupKind, ids: Iterable[int],
                    placement: UnitPlacement) -> ColumnElement[bool]:
    """Observations of any of these units of one kind"""
    units = _units_of_kind(tree, kind, ids)     # an id of another kind or unknown matches nothing
    if not units:
        return false()
    if UnitPlacement(placement) is UnitPlacement.RECORDED:
        # One subquery for every unit of the kind: an IN in the top-level AND, a semi-join on MariaDB
        return recorded_in(units)
    posts = frozenset().union(*(unit_post_ids(tree, kind, unit_id) for unit_id in units))
    return col(Observation.post_id).in_(sorted(posts - tree.archived_posts))


def unit_ids_of_kind(tree: ScopeTree, unit_ids: Mapping[ScopeGroupKind, Optional[Iterable[int]]]) -> List[int]:
    """The ids of the unit fields (asked_unit_ids) naming a known group of the field's kind (another id matches
    nothing and is shown as its number)"""
    return sorted(unit_id for kind, ids in unit_ids.items() for unit_id in _units_of_kind(tree, kind, ids or ()))


@dataclass(frozen=True)
class UnitLabel:
    """A unit as a report shows it: today's name, archived today or not"""
    id: int
    name: str
    archived: bool


async def unit_labels(session: AsyncSession, group_ids: Iterable[int]) -> Dict[int, UnitLabel]:
    """group id -> its label (one query); an unknown id is left out"""
    ids = sorted(set(group_ids))
    if not ids:
        return {}
    rows = await session.exec(select(ScopeGroup.id, ScopeGroup.name, ScopeGroup.is_deleted).where(col(ScopeGroup.id).in_(ids)))
    return {group_id: UnitLabel(group_id, name, bool(is_deleted)) for group_id, name, is_deleted in rows.all()}


async def observation_unit_labels(session: AsyncSession, tree: ScopeTree, observations: Iterable[Observation],
                                  placement: UnitPlacement) -> Dict[int, Dict[str, UnitLabel]]:
    """observation id -> unit kind -> label: recorded, the units stored at its create; current, the units its post
    is in now (the observations come with their post loaded)"""
    observations = list(observations)
    units: Dict[int, Dict[str, int]] = {}
    if UnitPlacement(placement) is UnitPlacement.RECORDED:
        ids = sorted({observation.id for observation in observations})
        if ids:
            rows = await session.exec(
                select(ObservationUnit.observation_id, ScopeGroup.kind, ScopeGroup.id)
                .join(ScopeGroup, col(ScopeGroup.id) == col(ObservationUnit.group_id))
                .where(col(ObservationUnit.observation_id).in_(ids))
            )
            for observation_id, kind, group_id in rows.all():
                units.setdefault(observation_id, {})[kind] = group_id
    else:
        for observation in observations:
            post_group = observation.post.group_id if observation.post is not None else None
            units[observation.id] = post_units(tree, post_group)
    labels = await unit_labels(session, (group_id for found in units.values() for group_id in found.values()))
    return {observation_id: {kind: labels[group_id] for kind, group_id in found.items() if group_id in labels}
            for observation_id, found in units.items()}
