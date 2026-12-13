"""Binding a post to a place: the place a request names, found or created.

A request names a place by id (place_id) or by text (place_text, with an optional place_parent_id that narrows the
match and is the parent of a place created from it). The work is split so that the route owns the order of the
checks, the locks and the 403 (a service cannot raise it):

- find_place: the places a text could mean, by lookup only (no write);
- lock_place: a place row locked shared by id, before the row of a post (the post's lock takes the snapshot, the place
  row another request may change must be locked before it: a merge or an archive of the place waits, so a post is never
  bound to a place merged a moment ago, and the two never deadlock);
- create_manual_place: a manual settlement under a hromada or a raion (the route checked place.create first).

Names are compared normalised (names.normalise_place_name): the apostrophe variants and the case do not matter,
Latin is never transliterated. No FastAPI: errors are CodedError.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from sqlalchemy import false, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.errors import ErrorCode, PlaceCandidate
from app.backend.enums.general import PlaceLevel, PlaceSource
from app.backend.errors.coded import CodedError
from app.backend.models.place import Place
from app.backend.services.places.names import clean_place_name, normalise_place_name
from app.backend.services.places.refs import place_refs
from app.backend.utils.db_errors import is_unique_violation_of
from app.backend.utils.row_locks import lock, lock_first

MAX_CANDIDATES = 20
# The best (most specific) level first: a village named like its hromada is the village
LEVEL_RANK: Dict[str, int] = {
    PlaceLevel.SETTLEMENT.value: 0, PlaceLevel.CITY_DISTRICT.value: 1, PlaceLevel.HROMADA.value: 2,
    PlaceLevel.RAION.value: 3, PlaceLevel.OBLAST.value: 4,
}
# What a new place may sit under (API: a hromada or a raion; no parent: directly in the dictionary)
PARENT_LEVELS = (PlaceLevel.HROMADA.value, PlaceLevel.RAION.value)


@dataclass(frozen=True)
class PlaceMatch:
    """Live places a text could mean: the ids at the best level, in id order. One id: that is the place."""
    place_ids: List[int] = field(default_factory=list)

    @property
    def single(self) -> Optional[int]:
        return self.place_ids[0] if len(self.place_ids) == 1 else None


def manual_key(parent_id: Optional[int], name_search: str) -> str:
    """The value of places.manual_key: its unique index is what stops two requests creating one name"""
    return f"{parent_id or 0}:{name_search}"


async def find_place(session: AsyncSession, text: str, parent_id: Optional[int]) -> PlaceMatch:
    """The live places named like text (normalised), inside parent_id when given (its children and everything below
    it), at the most specific level that has any; none: an empty match. Lookup only."""
    query = select(Place.id, Place.level).where(
        col(Place.name_search) == normalise_place_name(text), col(Place.is_deleted) == false())
    if parent_id is not None:
        query = query.where(or_(
            col(Place.parent_id) == parent_id, col(Place.oblast_id) == parent_id, col(Place.raion_id) == parent_id,
            col(Place.hromada_id) == parent_id, col(Place.settlement_id) == parent_id))
    rows = (await session.exec(query.order_by(col(Place.id)))).all()
    if not rows:
        return PlaceMatch([])
    best = min(LEVEL_RANK.get(level, len(LEVEL_RANK)) for _, level in rows)
    return PlaceMatch([place_id for place_id, level in rows if LEVEL_RANK.get(level, len(LEVEL_RANK)) == best])


async def candidates_of(session: AsyncSession, place_ids: List[int]) -> List[PlaceCandidate]:
    """The candidates of an ambiguous answer: id, name, level and the path names (at most MAX_CANDIDATES)"""
    refs = await place_refs(session, place_ids[:MAX_CANDIDATES])
    return [PlaceCandidate(id=ref.id, name=ref.name, level=ref.level, path=ref.path)
            for _, ref in sorted(refs.items())]


async def place_state(session: AsyncSession, place_id: int) -> Optional[bool]:
    """Archived flag of a place by a plain read; None: there is no such place. The authoritative answer is read under
    lock_place"""
    row = (await session.exec(select(Place.is_deleted).where(col(Place.id) == place_id))).first()
    return None if row is None else bool(row)


async def lock_place(session: AsyncSession, place_id: int, first: bool = False) -> Optional[bool]:
    """The row of a place locked shared, by id with plain columns: True when it is archived, False when live, None when
    there is no such place. first: the first statement of the write (it ends the read transaction of the request); the
    id comes from the client and may not exist, the stated exception to "never lock a row that may not exist" (the
    same as the home node of a user): a shared lock by primary key on an id that does not exist takes a gap lock
    (shared, so lockers of the same gap do not wait for each other), which can hold up an insert into that gap: the
    writers that insert places (create, merge targets) take no lock of an unchecked id before their own insert except
    this one, and the verified races (tests/docker/places_races.py) show no deadlock from it.
    Shared: binds run side by side; an archive, a merge or an edit of the place takes it FOR
    UPDATE and waits for them."""
    take = lock_first if first else lock
    row = await take(session, select(Place.id, Place.is_deleted).where(col(Place.id) == place_id), shared=True)
    return None if row is None else bool(row[1])


async def lock_place_for_update(session: AsyncSession, place_id: int, first: bool = False) -> Optional[Place]:
    """The Place row locked FOR UPDATE (edit, archive, restore, merge)"""
    take = lock_first if first else lock
    return await take(session, select(Place).where(col(Place.id) == place_id))


def ancestors_under(parent: Optional[Place]) -> Tuple[Optional[int], Optional[int], Optional[int], Optional[int]]:
    """oblast, raion, hromada and settlement ids of a place under parent (the parent's own id in its own slot)"""
    if parent is None:
        return (None, None, None, None)
    oblast, raion, hromada, settlement = parent.oblast_id, parent.raion_id, parent.hromada_id, parent.settlement_id
    if parent.level == PlaceLevel.OBLAST.value:
        oblast = parent.id
    elif parent.level == PlaceLevel.RAION.value:
        raion = parent.id
    elif parent.level == PlaceLevel.HROMADA.value:
        hromada = parent.id
    elif parent.level == PlaceLevel.SETTLEMENT.value:
        settlement = parent.id
    return (oblast, raion, hromada, settlement)


async def check_parent(session: AsyncSession, parent_id: Optional[int]) -> Optional[Place]:
    """The parent of a new place, read under the caller's shared lock: it exists (CodedError place_not_found), is not
    archived (place_archived) and is a hromada or a raion (the caller answers 422 place_parent_level when the
    returned place's level is outside PARENT_LEVELS, see parent_level_ok)."""
    if parent_id is None:
        return None
    parent = (await session.exec(select(Place).where(col(Place.id) == parent_id))).first()
    if parent is None:
        raise CodedError(ErrorCode.PLACE_NOT_FOUND, place_id=parent_id)
    if parent.is_deleted:
        raise CodedError(ErrorCode.PLACE_ARCHIVED, place_id=parent_id)
    return parent


def parent_level_ok(parent: Optional[Place]) -> bool:
    return parent is None or parent.level in PARENT_LEVELS


async def create_manual_place(session: AsyncSession, text: str, parent: Optional[Place], actor_id: int) -> Place:
    """A manual settlement under parent (None: no parent), flushed, not committed. The caller holds the parent locked
    shared, checked place.create, and rolls back and runs the whole write again when the unique index of manual_key
    refuses it (a concurrent request created the name first: the lookup then finds it). A name that exists archived
    is CodedError place_archived (restore it or choose another); a live one cannot be here (the caller looked)."""
    name = clean_place_name(text)
    name_search = normalise_place_name(name)
    parent_id = parent.id if parent is not None else None
    key = manual_key(parent_id, name_search)
    existing = (await session.exec(select(Place.id, Place.is_deleted).where(col(Place.manual_key) == key))).first()
    if existing is not None:
        if existing[1]:
            raise CodedError(ErrorCode.PLACE_ARCHIVED, place_id=existing[0])
        raise CodedError(ErrorCode.PLACE_NAME_TAKEN, place_id=existing[0])
    oblast_id, raion_id, hromada_id, settlement_id = ancestors_under(parent)
    place = Place(level=PlaceLevel.SETTLEMENT.value, name=name, name_search=name_search, parent_id=parent_id,
                  oblast_id=oblast_id, raion_id=raion_id, hromada_id=hromada_id, settlement_id=settlement_id,
                  source=PlaceSource.MANUAL.value, manual_key=key, created_by=actor_id)
    session.add(place)
    try:
        await session.flush()
    except IntegrityError as exc:
        if not is_unique_violation_of(exc, "places", "uq_places_manual_key"):
            raise
        raise CodedError(ErrorCode.PLACE_NAME_TAKEN) from exc
    return place
