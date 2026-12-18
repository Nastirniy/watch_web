"""Helpers of the observation tests"""
import io
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import openpyxl
from sqlmodel import col, select

from app.backend.auth.scope import Node
from app.backend.enums.general import Permissions
from app.backend.models.observation import Observation, Tag
from app.backend.models.user import UserSession
from app.backend.services.observation_report_service import _HEADERS_ALL_FIELDS
from tests.helpers import (
    assign,
    give,
    make_admin,
    make_dictionary,
    make_group,
    make_media,
    make_observation,
    make_place,
    make_post,
    make_role,
    make_user,
)


async def attach_tag(db, observation, tag_id):
    tag = (await db.exec(select(Tag).where(col(Tag.id) == tag_id))).one()
    loaded = (await db.exec(select(Observation).where(col(Observation.id) == observation.id))).one()
    await db.refresh(loaded, ["tags"])
    loaded.tags.append(tag)
    db.add(loaded)
    await db.commit()


async def _touch_session(db, user):
    """A live session of the user (online: its last activity is now)"""
    now = datetime.now(timezone.utc)
    db.add(UserSession(id=uuid.uuid4().hex, user_id=user.id, expires_at=now + timedelta(hours=1), last_activity=now))
    await db.commit()


async def _observation(db, user, post, signal_type_id, status="active", archived=False, age_days=0):
    observation = await make_observation(db, user, post, signal_type_id)
    observation.status = status
    observation.is_deleted = archived
    if age_days:
        observation.created_at = datetime.now(timezone.utc) - timedelta(days=age_days)
    db.add(observation)
    await db.commit()
    await db.refresh(observation)
    return observation


async def make_statistics_world(db):
    """The data the dashboard figures count (GET /statistics), the figures worked out by hand for a caller who holds
    statistics.view at the group (world.scoped) and for one who holds it at the root (world.admin).

    Posts: a and b under the group (a place each), c outside it, d archived under it. Observations created now
    unless noted: a has 3 active and 1 disappeared, one archived and one 60 days old; b one active; c two active.
    The counts differ per post (4, 1, 2), so the by_post order is defined. Media: a 100 bytes image and an archived
    1000 bytes one, b a 200 bytes video (poster pending), c a 400 bytes image, and a 5000 bytes image of no
    observation (only the root counts it). Users: scoped (home a, the caller), online_a (home a, live session),
    inactive_b and plain_b (home b), archived_a (home a, archived), group_user (home group), at_c (home c), homeless.
    Of the scoped caller's users: total 5, active 4, online 2 (scoped through its request, online_a), deleted 1."""
    ids = await make_dictionary(db)
    group = await make_group(db)
    a = await make_post(db, group_id=group.id)
    b = await make_post(db, group_id=group.id)
    c = await make_post(db)
    d = await make_post(db, group_id=group.id)
    d.is_deleted = True
    place_a, place_b = await make_place(db), await make_place(db)
    a.place_id, b.place_id = place_a.id, place_b.id
    db.add_all([a, b, d])
    await db.commit()

    scoped = await make_user(db, post_id=a.id)
    await give(db, scoped, [Permissions.STATISTICS_VIEW], Node.group(group.id))
    online_a = await make_user(db, post_id=a.id)
    await _touch_session(db, online_a)
    plain_b = await make_user(db, post_id=b.id)
    inactive_b = await make_user(db, post_id=b.id)
    inactive_b.is_active = False
    archived_a = await make_user(db, post_id=a.id)
    archived_a.is_deleted = True
    group_user = await make_user(db, home_group_id=group.id)
    at_c = await make_user(db, post_id=c.id)
    homeless = await make_user(db)
    db.add_all([inactive_b, archived_a])
    await db.commit()
    admin = await make_admin(db)

    signal = ids["signal_type_id"]
    for status in ("active", "active", "disappeared"):
        await _observation(db, scoped, a, signal, status=status)
    obs_a = await _observation(db, scoped, a, signal)
    await _observation(db, scoped, a, signal, archived=True)
    await _observation(db, scoped, a, signal, age_days=60)
    obs_b = await _observation(db, scoped, b, signal)
    obs_c = await _observation(db, scoped, c, signal)
    await _observation(db, scoped, c, signal)
    await make_media(db, obs_a, scoped, file_size=100)
    await make_media(db, obs_a, scoped, file_size=1000, is_deleted=True)
    await make_media(db, obs_b, scoped, media_type="video", file_size=200)
    await make_media(db, obs_c, scoped, file_size=400)
    await make_media(db, obs_a, scoped, file_size=5000, observation_id=None)
    return SimpleNamespace(
        group=group, a=a, b=b, c=c, d=d, place_a=place_a, place_b=place_b, scoped=scoped, admin=admin,
        online_a=online_a, plain_b=plain_b, inactive_b=inactive_b, archived_a=archived_a, group_user=group_user,
        at_c=at_c, homeless=homeless, signal_type_id=signal,
    )


def report_filter_block(response, first_header=_HEADERS_ALL_FIELDS[0]):
    """The filter block of a report answer: the label of each filter row (ending in a colon) to its value; first_header
    is the first column header of the layout, which ends the block"""
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
    header_at = next(i for i, row in enumerate(rows) if row[0] == first_header)
    return {row[0]: row[1] for row in rows[:header_at] if row[0] and str(row[0]).endswith(":")}


async def make_report_reader(db, node, *extra, user_type=None):
    """A user holding observation.view and export.create at the node, plus each (permission, node) of extra"""
    role = await make_role(db, [Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE])
    user = await make_user(db, user_type=user_type)
    await assign(db, user, role, node)
    for permission, at in extra:
        await assign(db, user, await make_role(db, [permission]), at)
    return user
