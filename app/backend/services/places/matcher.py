"""Binding the posts typed before places existed (region and city text) to a place: the match-posts backfill.

A post is matched only when the typed text points at exactly one settlement: the normalised city equals the name of
the settlement, and the normalised region is contained in the name of that settlement's oblast ("Київська" in
"київська область"). Zero or several settlements, or a post without a region or a city, are reported and left alone:
nothing is guessed. A bind is one transaction per post with the rules of the API: the place row shared first, then the
post, the audit row (post.update, via match_posts) and the commit together. A post that was bound meanwhile is skipped.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Optional, Set

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.tree.scope import Node
from app.backend.enums.audit import AuditEvent
from app.backend.enums.general import PlaceCategory, PlaceLevel
from app.backend.models.place import Place
from app.backend.models.post import Post
from app.backend.services.audit import create_audit_log
from app.backend.services.places.names import normalise_place_name
from app.backend.services.places.resolve import lock_place
from app.backend.utils.columns import not_archived, select_columns
from app.backend.utils.row_locks import lock

VIA = "match_posts"
CHUNK = 500
_REGION_WORD = re.compile(r"\s*\b(область|обл\.?)\s*$")
# A settlement type typed before the name: "м. Київ", "с.Рудне", "смт Нове", "селище міського типу Нове", "місто Київ"
_SETTLEMENT_PREFIX = re.compile(r"^(?:селище міського типу|селище|смт|село|сел|місто|м|с)(?:\.\s*|\s+)(?=\S)")


class MatchStatus(str, Enum):
    MATCHED = "matched"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"
    NO_TEXT = "no_text"


@dataclass(frozen=True)
class PostMatch:
    post_id: int
    post_name: str
    post_code: str
    region: Optional[str]
    city: Optional[str]
    status: MatchStatus
    place_id: Optional[int] = None
    candidates: int = 0
    note: str = ""        # how a match was made when it is not the plain one ("special city: Kyiv")


@dataclass
class MatchCounts:
    matched: int = 0
    bound: int = 0
    skipped: int = 0      # matched but changed meanwhile (bound by someone else, archived place or post)
    ambiguous: int = 0
    unknown: int = 0
    no_text: int = 0


def region_text(region: str) -> str:
    """The normalised region without a trailing "область" / "обл." (people type the short form)"""
    return _REGION_WORD.sub("", _SETTLEMENT_PREFIX.sub("", normalise_place_name(region))).strip()


def city_text(city: str) -> str:
    """The normalised city without a settlement type before it ("м.", "с.", "смт", "селище", "село", "місто")"""
    return _SETTLEMENT_PREFIX.sub("", normalise_place_name(city)).strip()


def special_city_accepts(region: str, name_search: str) -> bool:
    """A special city (Kyiv, Sevastopol: an oblast-level place) takes a post whose region is empty, the city itself
    (with or without "м."), or the oblast named after it ("Київська область": the stem of the city's name)"""
    wanted = region_text(region)
    return wanted == "" or wanted.startswith(name_search)


async def plan_matches(session: AsyncSession) -> List[PostMatch]:
    """One decision for every active post without a place, by post id. Candidates for a city: the settlements of that
    name whose oblast name contains the region, and the special cities (Kyiv, Sevastopol) of that name whose rule
    accepts the region; exactly one is a match, several are ambiguous, none unknown. Never a guess between two."""
    rows = (await session.exec(
        select_columns(Post.id, Post.name, Post.code, Post.region, Post.city)
        .where(col(Post.place_id).is_(None), not_archived(Post)).order_by(col(Post.id)))).all()
    cities: Set[str] = {city_text(city) for _, _, _, _, city in rows if city and city_text(city)}
    by_city: Dict[str, List[Place]] = {}
    ordered = sorted(cities)
    for start in range(0, len(ordered), CHUNK):
        found = await session.exec(select(Place).where(
            (col(Place.level) == PlaceLevel.SETTLEMENT.value) | (col(Place.category) == PlaceCategory.SPECIAL_CITY.value),
            not_archived(Place), col(Place.name_search).in_(ordered[start:start + CHUNK])))
        for place in found.all():
            by_city.setdefault(place.name_search, []).append(place)
    oblast_ids = sorted({place.oblast_id for places in by_city.values() for place in places if place.oblast_id})
    oblast_names: Dict[int, str] = {}
    for start in range(0, len(oblast_ids), CHUNK):
        found_oblasts = await session.exec(
            select(Place.id, Place.name_search).where(col(Place.id).in_(oblast_ids[start:start + CHUNK])))
        oblast_names.update({oblast_id: name for oblast_id, name in found_oblasts.all() if oblast_id is not None})
    plan: List[PostMatch] = []
    for post_id, name, code, region, city in rows:
        if not (city and city_text(city)):
            plan.append(PostMatch(post_id, name, code, region, city, MatchStatus.NO_TEXT))
            continue
        wanted = region_text(region or "")
        hits: List[Place] = []
        for place in by_city.get(city_text(city), []):
            if place.category == PlaceCategory.SPECIAL_CITY.value:
                if special_city_accepts(region or "", place.name_search):
                    hits.append(place)
            elif wanted and place.oblast_id in oblast_names and wanted in oblast_names[place.oblast_id]:
                hits.append(place)
        if not hits and not wanted:
            plan.append(PostMatch(post_id, name, code, region, city, MatchStatus.NO_TEXT))
        elif len(hits) == 1 and hits[0].id is not None:
            special = hits[0].category == PlaceCategory.SPECIAL_CITY.value
            plan.append(PostMatch(post_id, name, code, region, city, MatchStatus.MATCHED, hits[0].id, 1,
                                  "special city" if special else ""))
        else:
            plan.append(PostMatch(post_id, name, code, region, city,
                                  MatchStatus.AMBIGUOUS if hits else MatchStatus.UNKNOWN, None, len(hits)))
    return plan


async def bind_post(session_maker: async_sessionmaker[AsyncSession], match: PostMatch) -> bool:
    """Bind one matched post in its own transaction (place row shared first, then the post, the audit row, the commit);
    False when it changed meanwhile and nothing was written"""
    if match.place_id is None:
        raise RuntimeError("unreachable: only a matched post is bound")
    async with session_maker() as session:
        archived = await lock_place(session, match.place_id, first=True)
        if archived is not False:
            await session.rollback()
            return False
        post = await lock(session, select(Post).where(col(Post.id) == match.post_id))
        if post is None or post.is_deleted or post.place_id is not None:
            await session.rollback()
            return False
        old_values = post.model_dump()
        post.place_id = match.place_id
        post.updated_at = datetime.now(timezone.utc)
        session.add(post)
        await session.flush()
        await create_audit_log(
            session, AuditEvent.POST_UPDATE, scope=Node.post(post.id), resource_id=post.id,
            params={"post_name": post.name, "post_code": post.code, "via": VIA},
            old_values=old_values, new_values=post.model_dump())
        await session.commit()
        return True


async def match_posts(session_maker: async_sessionmaker[AsyncSession], apply: bool) -> "MatchResult":
    """Plan the matches and, with apply, bind the matched posts; the plan is returned in both cases"""
    async with session_maker() as session:
        plan = await plan_matches(session)
        await session.rollback()
    counts = MatchCounts()
    for match in plan:
        if match.status is MatchStatus.MATCHED:
            counts.matched += 1
            if apply:
                if await bind_post(session_maker, match):
                    counts.bound += 1
                else:
                    counts.skipped += 1
        elif match.status is MatchStatus.AMBIGUOUS:
            counts.ambiguous += 1
        elif match.status is MatchStatus.UNKNOWN:
            counts.unknown += 1
        else:
            counts.no_text += 1
    return MatchResult(plan, counts)


@dataclass(frozen=True)
class MatchResult:
    plan: List[PostMatch]
    counts: MatchCounts
