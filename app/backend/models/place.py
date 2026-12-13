from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Optional

from sqlalchemy import Index, Numeric, false
from sqlmodel import JSON, Column, Field, SQLModel


class Place(SQLModel, table=True):
    """A unit of the administrative-territorial division, from an oblast down to a village, or a city district (the
    places dictionary). A tree: parent_id, and the four ancestors denormalised (a row's own id is not repeated in its
    own level's column: a raion has oblast_id only, a settlement has all but settlement_id), so "this place and
    everything under it" is one condition (services/places/area.py).

    code (KATOTTG, UA + 17 digits) is set for rows of the codifier and null for a place added by hand (source
    manual). name_search is normalise_place_name(name). manual_key is null for codifier rows and
    "<parent_id or 0>:<name_search>" for a manual one: its unique index stops two requests creating the same name
    (a NULL never collides, MariaDB has no partial index). A place is archived, never removed: posts point at it.
    Coordinates are settlement-level and optional. created_by is an actor column (no foreign key since 028).
    """
    __tablename__ = "places"
    __table_args__ = (
        Index("uq_places_code", "code", unique=True),
        Index("uq_places_manual_key", "manual_key", unique=True),
        Index("ix_places_name_search", "name_search"),
        Index("ix_places_parent_id", "parent_id"),
        Index("ix_places_oblast_level", "oblast_id", "level"),
        Index("ix_places_raion_id", "raion_id"),
        Index("ix_places_hromada_id", "hromada_id"),
        Index("ix_places_settlement_id", "settlement_id"),
    )

    id: int = Field(default=None, primary_key=True)   # the type of a stored row: None only until the insert's flush
    code: Optional[str] = Field(default=None, max_length=19)
    level: str = Field(max_length=16)
    category: Optional[str] = Field(default=None, max_length=1)
    name: str = Field(max_length=255)
    name_search: str = Field(max_length=255)
    parent_id: Optional[int] = Field(default=None, foreign_key="places.id")
    oblast_id: Optional[int] = Field(default=None)
    raion_id: Optional[int] = Field(default=None)
    hromada_id: Optional[int] = Field(default=None)
    settlement_id: Optional[int] = Field(default=None)
    latitude: Optional[Decimal] = Field(default=None, sa_column=Column(Numeric(9, 6), nullable=True))
    longitude: Optional[Decimal] = Field(default=None, sa_column=Column(Numeric(9, 6), nullable=True))
    source: str = Field(default="codifier", max_length=10)
    manual_key: Optional[str] = Field(default=None, max_length=300)
    edition_id: Optional[int] = Field(default=None)
    is_deleted: bool = Field(default=False, sa_column_kwargs={"server_default": false(), "nullable": False})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: Optional[int] = Field(default=None)


class PlaceEdition(SQLModel, table=True):
    """One load of a codifier edition (cli places import): the order, the date, the source file's hash (the same file
    twice is a no-op) and what the load changed"""
    __tablename__ = "place_editions"
    __table_args__ = (Index("uq_place_editions_file_sha256", "file_sha256", unique=True),)

    id: int = Field(default=None, primary_key=True)
    order_number: str = Field(max_length=32)
    edition_date: date
    file_name: str = Field(max_length=255)
    file_sha256: str = Field(max_length=64)
    loaded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    counts: Dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
