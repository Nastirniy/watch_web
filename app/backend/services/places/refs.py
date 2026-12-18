"""How a place is shown: its name and the units above it (the oblast, the raion, the hromada, the settlement).

One query for the places of a page and one for their ancestors, like services/scope/units.py post_unit_names. No FastAPI:
the routes turn the dataclasses into response models.
"""
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.general import PlaceCategory, PlaceLevel
from app.backend.models.place import Place
from app.backend.utils.columns import select_columns


@dataclass(frozen=True)
class PlaceName:
    id: int
    name: str


@dataclass(frozen=True)
class PlaceRef:
    """A place with the names of its ancestors; the level of the place itself is never in its own ancestor slot"""
    id: int
    name: str
    level: str
    category: Optional[str]
    oblast: Optional[PlaceName]
    raion: Optional[PlaceName]
    hromada: Optional[PlaceName]
    settlement: Optional[PlaceName]
    is_deleted: bool

    def region_for(self, stored: Optional[str]) -> Optional[str]:
        """What the legacy field region shows for a post bound here: the oblast's name (the place itself at the
        level of an oblast, Kyiv and Sevastopol included); a place that has no oblast above it and is none (a manual
        place without a parent) knows no region, so the text stored on the post stays, as for a post without a place"""
        if self.oblast is not None:
            return self.oblast.name
        return self.name if self.level == PlaceLevel.OBLAST.value else stored

    @property
    def city_name(self) -> Optional[str]:
        """What the legacy field city shows: the settlement itself; the settlement above a city district (Kyiv is the
        city of its own districts); nothing for a hromada, a raion or an oblast (no city is known there)"""
        if self.level == PlaceLevel.SETTLEMENT.value or self.category == PlaceCategory.SPECIAL_CITY.value:
            return self.name
        if self.level == PlaceLevel.CITY_DISTRICT.value:
            if self.settlement is not None:
                return self.settlement.name
            if self.oblast is not None:
                return self.oblast.name        # a district of Kyiv or Sevastopol: its parent is the city at oblast level
        return None

    @property
    def path(self) -> List[str]:
        """Names of the oblast, raion, hromada and settlement above the place, from the top"""
        return [unit.name for unit in (self.oblast, self.raion, self.hromada, self.settlement) if unit is not None]


async def place_refs(session: AsyncSession, place_ids: Iterable[int]) -> Dict[int, PlaceRef]:
    """The refs of these places (archived ones too: a bound post keeps showing its place)"""
    ids = sorted(set(place_ids))
    if not ids:
        return {}
    rows = (await session.exec(select_columns(
        Place.id, Place.name, Place.level, Place.category, Place.oblast_id, Place.raion_id, Place.hromada_id,
        Place.settlement_id, Place.is_deleted).where(col(Place.id).in_(ids)))).all()
    wanted: Set[int] = set()
    for row in rows:
        wanted.update(unit_id for unit_id in row[4:8] if unit_id is not None)
    names: Dict[int, str] = {}
    if wanted:
        named = (await session.exec(select(Place.id, Place.name).where(col(Place.id).in_(sorted(wanted))))).all()
        names = {unit_id: name for unit_id, name in named}

    def unit(unit_id: Optional[int]) -> Optional[PlaceName]:
        return PlaceName(unit_id, names[unit_id]) if unit_id is not None and unit_id in names else None

    return {
        place_id: PlaceRef(id=place_id, name=name, level=level, category=category, oblast=unit(oblast_id),
                           raion=unit(raion_id), hromada=unit(hromada_id), settlement=unit(settlement_id),
                           is_deleted=bool(is_deleted))
        for place_id, name, level, category, oblast_id, raion_id, hromada_id, settlement_id, is_deleted in rows
    }
