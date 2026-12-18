"""Places of units: which units have posts in an area, and the oblasts a unit's posts are in.

Both read the posts the caller sees (post.view in effect), not archived, through the request's scope tree: a unit
never reveals a place of a post the caller may not read.
"""
from collections import Counter
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Literal, Set, Union

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import Node
from app.backend.enums.general import Permissions
from app.backend.models.place import Place
from app.backend.models.post import Post
from app.backend.services.places.area import posts_in_area
from app.backend.utils.columns import not_archived

CHUNK = 500


@dataclass(frozen=True)
class UnitPlace:
    """An oblast with the number of a unit's visible active posts in it"""
    id: int
    name: str
    post_count: int


async def units_with_posts_in_area(session: AsyncSession, auth: AuthContext, place_ids: Iterable[int]) -> FrozenSet[int]:
    """The ids of the units (corps and brigades) holding at least one active post in the area that the caller sees
    (post.view in effect): the post's current units, from the request's tree"""
    viewable = auth.posts_with(Permissions.POST_VIEW)
    rows = await session.exec(select(Post.id, Post.group_id).where(posts_in_area(place_ids), not_archived(Post)))
    units: Set[int] = set()
    for post_id, group_id in rows.all():
        if group_id is not None and (viewable is None or post_id in viewable):
            units.update(auth.tree.units_of_group(group_id).values())
    return frozenset(units)


async def unit_places(session: AsyncSession, auth: AuthContext, unit_ids: Iterable[int],
                      viewable: Union[FrozenSet[int], None, Literal["read"]] = "read") -> Dict[int, List[UnitPlace]]:
    """unit id -> the oblasts of its visible active posts (a place with no oblast above it is its own), the most posts
    first, then by name; a unit without bound posts has an empty list. viewable: the caller's post.view posts when the
    caller has read them already (None: every post); "read": read them here"""
    if viewable == "read":
        viewable = auth.posts_with(Permissions.POST_VIEW)
    tree = auth.tree
    posts_of: Dict[int, FrozenSet[int]] = {}
    for unit_id in set(unit_ids):
        posts_of[unit_id] = frozenset(
            post_id for post_id in tree.posts_under(Node.group(unit_id))
            if post_id not in tree.archived_posts and (viewable is None or post_id in viewable))
    wanted = sorted(set().union(*posts_of.values())) if posts_of else []
    oblast_of: Dict[int, int] = {}
    for start in range(0, len(wanted), CHUNK):
        links = await session.exec(
            select(Post.id, func.coalesce(col(Place.oblast_id), col(Place.id)))
            .join(Place, col(Place.id) == col(Post.place_id)).where(col(Post.id).in_(wanted[start:start + CHUNK])))
        oblast_of.update({post_id: oblast_id for post_id, oblast_id in links.all() if oblast_id is not None})
    names: Dict[int, str] = {}
    oblasts = sorted(set(oblast_of.values()))
    for start in range(0, len(oblasts), CHUNK):
        named = await session.exec(select(Place.id, Place.name).where(col(Place.id).in_(oblasts[start:start + CHUNK])))
        names.update({place_id: name for place_id, name in named.all() if place_id is not None})
    out: Dict[int, List[UnitPlace]] = {}
    for unit_id, posts in posts_of.items():
        counts = Counter(oblast_of[post_id] for post_id in posts if post_id in oblast_of)
        out[unit_id] = sorted((UnitPlace(place_id, names[place_id], count) for place_id, count in counts.items()),
                              key=lambda item: (-item.post_count, item.name, item.id))
    return out
