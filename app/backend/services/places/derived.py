"""The legacy region and city of a post as SQL expressions.

A post bound to a place shows the region and city of that place (services/places/refs.py PlaceRef.region_name /
city_name); a post without one shows the text stored on it. The legacy filters region*, city* and the city sort must
see the same value the response shows, so they read these expressions: for a bound post the place's names (in the
form the search key stores: normalised), for an unbound one the stored text normalised by the same rules in SQL
(lower case, every apostrophe form to U+0027).
"""
from typing import Any, Literal

from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col

from app.backend.enums.general import PlaceCategory, PlaceLevel
from app.backend.models.place import Place
from app.backend.models.post import Post
from app.backend.services.places.names import APOSTROPHES

NameForm = Literal["display", "search"]


def normalised_sql(expression: Any) -> ColumnElement[str]:
    """normalise_place_name in SQL for stored free text: lower case, apostrophes alike (whitespace is left as typed)"""
    text = func.lower(expression)
    for char in APOSTROPHES:
        if char != "'":
            text = func.replace(text, char, "'")
    return text


def _name(place: Any, form: NameForm) -> Any:
    return col(place.name) if form == "display" else col(place.name_search)


def derived_region(form: NameForm) -> ColumnElement[str]:
    """The region of a post: the oblast name of its place (the place itself at oblast level), else its stored text (a
    place with no oblast above it that is no oblast, such as a manual place without a parent, knows no region)"""
    own, oblast = aliased(Place), aliased(Place)
    stored = col(Post.region) if form == "display" else normalised_sql(col(Post.region))
    shown = func.coalesce(_name(oblast, form),
                          case((col(own.level) == PlaceLevel.OBLAST.value, _name(own, form)), else_=stored))
    bound = (select(shown).select_from(own).outerjoin(oblast, col(oblast.id) == col(own.oblast_id))
             .where(col(own.id) == col(Post.place_id)).scalar_subquery())
    return case((col(Post.place_id).is_not(None), bound), else_=stored)


def derived_city(form: NameForm) -> ColumnElement[str]:
    """The city of a post: its settlement, Kyiv and Sevastopol for themselves and their districts, the settlement
    above a city district; null for a hromada, a raion or an oblast; a post without a place keeps its stored text"""
    own, oblast, settlement = aliased(Place), aliased(Place), aliased(Place)
    shown = case(
        (col(own.level) == PlaceLevel.SETTLEMENT.value, _name(own, form)),
        (col(own.category) == PlaceCategory.SPECIAL_CITY.value, _name(own, form)),
        (col(own.level) == PlaceLevel.CITY_DISTRICT.value,
         func.coalesce(_name(settlement, form), _name(oblast, form))),
        else_=None,
    )
    bound = (select(shown).select_from(own)
             .outerjoin(oblast, col(oblast.id) == col(own.oblast_id))
             .outerjoin(settlement, col(settlement.id) == col(own.settlement_id))
             .where(col(own.id) == col(Post.place_id)).scalar_subquery())
    stored = col(Post.city) if form == "display" else normalised_sql(col(Post.city))
    return case((col(Post.place_id).is_not(None), bound), else_=stored)
