"""The names the report's filter block may print (POST /observations/report). A filter names a post, signal type,
tag, place or user by id; the block prints the name only where the caller may learn it, else the id as #<id>. This is
an access rule (what an export may tell a caller), so it lives in auth/, away from the layout of the workbook
(services/observation_report_service.py) and the data it reads (services/observation_report_data.py).
"""
from typing import Dict, List, Optional, Sequence, Set

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.context import AuthContext
from app.backend.enums.general import Permissions
from app.backend.filters.observation_report_filter import ObservationReportCriteria, ReportBand
from app.backend.models.observation import ObservationTag, SignalType, Tag
from app.backend.models.place import Place
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.services.observation_report_service import archived_name
from app.backend.utils.columns import select_columns

# Observation ids per read of the tags on the report's rows (an IN list of at most this many)
_TAG_READ_BATCH = 1000


async def _tags_on_rows(session: AsyncSession, tag_ids: List[int], observation_ids: List[int]) -> Set[int]:
    """The tags of tag_ids attached to an observation of the report (a preset loads no tags): read in batches,
    stopping once every one is found"""
    found: Set[int] = set()
    for start in range(0, len(observation_ids), _TAG_READ_BATCH):
        wanted = [tag_id for tag_id in tag_ids if tag_id not in found]
        if not wanted:
            break
        rows = await session.exec(select(ObservationTag.tag_id).distinct().where(
            col(ObservationTag.tag_id).in_(wanted),
            col(ObservationTag.observation_id).in_(observation_ids[start:start + _TAG_READ_BATCH])))
        found.update(rows.all())
    return found


async def printable_filter_names(session: AsyncSession, auth: AuthContext, criteria: ObservationReportCriteria,
                                 frequencies: Sequence[ReportBand]) -> Dict[str, Dict[int, str]]:
    """The names the report's filter rows may print, one read per kind, archived posts, signal types and tags
    marked: every post of post_ids (each was checked against the caller's scope); a signal type of signal_type_ids
    where signal_type.view is held anywhere or the type is in the rows; a tag of tag_ids where tag.view is held
    anywhere or the tag is on a row; a user of user_ids / disappeared_by_ids who is the caller, whose home node
    user.view covers (covers_home: a home post, a home group or none), or who is the author or disappeared_by of a row. Any other id stays #id."""
    observations = {band.observation_id: band.observation for band in frequencies}.values()
    names: Dict[str, Dict[int, str]] = {}
    if criteria.post_ids:
        post_rows = await session.exec(select(Post.id, Post.name, Post.is_deleted).where(col(Post.id).in_(criteria.post_ids)))
        names["posts"] = {post_id: archived_name(name, archived) for post_id, name, archived in post_rows.all()}
    if criteria.signal_type_ids:
        in_rows = {observation.signal_type_id for observation in observations}
        named_types = [type_id for type_id in criteria.signal_type_ids
                       if type_id in in_rows or auth.has_anywhere(Permissions.SIGNAL_TYPE_VIEW)]
        if named_types:
            type_rows = await session.exec(select(SignalType.id, SignalType.name, SignalType.is_deleted)
                                           .where(col(SignalType.id).in_(named_types)))
            names["signal_types"] = {type_id: archived_name(name, archived) for type_id, name, archived in type_rows.all()}
    if criteria.tag_ids:
        named_tags = list(criteria.tag_ids)
        if not auth.has_anywhere(Permissions.TAG_VIEW):
            named_tags = sorted(await _tags_on_rows(session, named_tags, [o.id for o in observations]))
        if named_tags:
            tag_rows = await session.exec(select(Tag.id, Tag.name, Tag.is_deleted).where(col(Tag.id).in_(named_tags)))
            names["tags"] = {tag_id: archived_name(name, archived) for tag_id, name, archived in tag_rows.all()}
    if criteria.place_ids:
        # Places are a dictionary every logged-in user reads: any id may be named
        place_rows = await session.exec(select(Place.id, Place.name, Place.is_deleted)
                                        .where(col(Place.id).in_(criteria.place_ids)))
        names["places"] = {place_id: archived_name(name, archived) for place_id, name, archived in place_rows.all()}
    asked_users = set(criteria.user_ids or ()) | set(criteria.disappeared_by_ids or ())
    if asked_users:
        users_in_rows: Set[Optional[int]] = {observation.user_id for observation in observations}
        users_in_rows |= {observation.disappeared_by for observation in observations}
        user_rows = await session.exec(
            select_columns(User.id, User.username, User.username_alias, User.post_id, User.home_group_id)
            .where(col(User.id).in_(sorted(asked_users))))
        names["users"] = {
            user_id: alias or username for user_id, username, alias, post_id, home_group_id in user_rows.all()
            if user_id == auth.user.id or user_id in users_in_rows
            or auth.covers_home(Permissions.USER_VIEW, post_id, home_group_id)
        }
    return names
