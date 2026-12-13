from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional

from pydantic import Field

from app.backend.enums.general import PlaceCategory, PlaceLevel, PlaceSource
from app.backend.models.place import Place, PlaceEdition
from app.backend.services.places.refs import PlaceName, PlaceRef
from app.backend.utils.validators import PlainTextModel, ResponseDatetime


class PlaceNameResponse(PlainTextModel):
    """A unit above a place: its id and today's name"""
    id: int
    name: str


class PlaceRefResponse(PlainTextModel):
    """The place of a post (and the short form of a place): its name and the units above it, as they are today"""
    id: int
    name: str
    level: PlaceLevel
    category: Optional[PlaceCategory] = Field(description="Category letter of the codifier; null for a place added by hand")
    oblast: Optional[PlaceNameResponse] = Field(description="The oblast above the place (the oblast of Kyiv and Sevastopol is the city itself); null for an oblast")
    raion: Optional[PlaceNameResponse] = Field(description="The raion above the place; null when there is none")
    hromada: Optional[PlaceNameResponse] = Field(description="The hromada above the place; null when there is none")
    settlement: Optional[PlaceNameResponse] = Field(description="The settlement above a city district; null otherwise")
    is_deleted: bool = Field(description="Archived: a post keeps it, a new binding to it is refused")


def _unit(unit: Optional[PlaceName]) -> Optional[PlaceNameResponse]:
    return PlaceNameResponse(id=unit.id, name=unit.name) if unit is not None else None


def place_ref_to_response(ref: PlaceRef) -> PlaceRefResponse:
    return PlaceRefResponse(
        id=ref.id, name=ref.name, level=PlaceLevel(ref.level),
        category=PlaceCategory(ref.category) if ref.category is not None else None, oblast=_unit(ref.oblast),
        raion=_unit(ref.raion), hromada=_unit(ref.hromada), settlement=_unit(ref.settlement), is_deleted=ref.is_deleted)


class PlaceResponse(PlainTextModel):
    """A place of the dictionary with its path"""
    id: int
    code: Optional[str] = Field(description="KATOTTG code (UA and 17 digits); null for a place added by hand")
    name: str
    level: PlaceLevel
    category: Optional[PlaceCategory] = Field(description="Category letter of the codifier; null for a place added by hand")
    parent_id: Optional[int] = Field(description="The place above; null for an oblast, a special-status city and a place added by hand without a parent")
    path: List[PlaceNameResponse] = Field(description="The units above the place from the top: oblast, raion, hromada, settlement")
    latitude: Optional[Decimal] = Field(description="Settlement-level coordinate, when known")
    longitude: Optional[Decimal] = Field(description="Settlement-level coordinate, when known")
    source: PlaceSource = Field(description="codifier: loaded from the official file; manual: added by hand")
    is_deleted: bool = Field(description="Archived: hidden from search unless include_deleted; bound posts keep it")
    created_at: ResponseDatetime
    updated_at: ResponseDatetime


def place_to_response(place: Place, refs: Mapping[int, PlaceRef]) -> PlaceResponse:
    """refs: place_refs of the page (the place itself among them gives the path)"""
    ref = refs.get(place.id)
    path = [PlaceNameResponse(id=unit.id, name=unit.name)
            for unit in ((ref.oblast, ref.raion, ref.hromada, ref.settlement) if ref is not None else ())
            if unit is not None]
    return PlaceResponse(
        id=place.id, code=place.code, name=place.name, level=PlaceLevel(place.level),
        category=PlaceCategory(place.category) if place.category is not None else None, parent_id=place.parent_id,
        path=path, latitude=place.latitude, longitude=place.longitude, source=PlaceSource(place.source),
        is_deleted=place.is_deleted, created_at=place.created_at, updated_at=place.updated_at)


class PlaceEditionResponse(PlainTextModel):
    """A loaded edition of the codifier (cli places import)"""
    id: int
    order_number: str = Field(description="Number of the ministry's order the edition was published with")
    edition_date: date
    file_name: str
    loaded_at: Optional[ResponseDatetime] = Field(description="When the load finished; null while it is running or was left half done")
    counts: Dict[str, int] = Field(description="What the load changed: added, renamed, moved, recategorised, archived, restored")


def edition_to_response(edition: PlaceEdition) -> PlaceEditionResponse:
    counts: Dict[str, Any] = edition.counts
    return PlaceEditionResponse(
        id=edition.id, order_number=edition.order_number, edition_date=edition.edition_date,
        file_name=edition.file_name, loaded_at=edition.loaded_at,
        counts={key: int(value) for key, value in counts.items() if isinstance(value, int)})
