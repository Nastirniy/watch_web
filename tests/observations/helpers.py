"""Helpers of the observation tests"""
from sqlmodel import col, select

from app.backend.models.observation import Observation, Tag


async def attach_tag(db, observation, tag_id):
    tag = (await db.exec(select(Tag).where(col(Tag.id) == tag_id))).one()
    loaded = (await db.exec(select(Observation).where(col(Observation.id) == observation.id))).one()
    await db.refresh(loaded, ["tags"])
    loaded.tags.append(tag)
    db.add(loaded)
    await db.commit()
