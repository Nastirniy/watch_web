"""One SQL condition for "this place and everything under it".

The places a request names are areas: an oblast stands for every settlement in it, a hromada for its villages, Kyiv
for its districts. A place row carries its ancestors (oblast_id, raion_id, hromada_id, settlement_id), so "inside" is
one set of indexed comparisons, never a walk of the tree. Every geographic filter goes through here.
"""
from typing import Iterable, List

from sqlalchemy import or_
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select

from app.backend.models.place import Place
from app.backend.models.post import Post


def place_area(place_ids: Iterable[int]) -> ColumnElement[bool]:
    """A condition on the places table: the places given and everything under them"""
    ids: List[int] = sorted(set(place_ids))
    return or_(col(Place.id).in_(ids), col(Place.oblast_id).in_(ids), col(Place.raion_id).in_(ids),
               col(Place.hromada_id).in_(ids), col(Place.settlement_id).in_(ids))


def posts_in_area(place_ids: Iterable[int]) -> ColumnElement[bool]:
    """A condition on posts: the post is bound to one of these places or to a place under them (archived places
    included: a post keeps its place). Posts without a place are never in an area."""
    return col(Post.place_id).in_(select(Place.id).where(place_area(place_ids)))
