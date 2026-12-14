"""Settlement coordinates (Q3.4): optional latitude / longitude of settlements and city districts, nothing else.

The file is data/places/coordinates-<date>.csv.gz (columns code, latitude, longitude), made on a development machine by
tools/places/wikidata_coordinates.py. A merge sets the values of the codes it lists and leaves every other row as it
is; a code of another level (an oblast, a raion, a hromada) is ignored; there are no coordinates of a post anywhere.
"""
import csv
import gzip
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, TextIO

from sqlalchemy import update
from sqlmodel import col

from app.backend.enums.audit import AuditEvent
from app.backend.enums.events import Dictionary
from app.backend.enums.general import PlaceLevel
from app.backend.models.place import Place
from app.backend.services.audit import create_audit_log
from app.backend.services.events.publish import publish_dictionary_changed
from app.backend.services.places.importer import SessionMaker
from app.backend.utils.columns import select_columns

CSV_COLUMNS = ("code", "latitude", "longitude")
COORDINATE_LEVELS = (PlaceLevel.SETTLEMENT.value, PlaceLevel.CITY_DISTRICT.value)
# Ukraine's bounding box with a margin: a swapped pair or a point in another country is a file error
LATITUDE_RANGE = (Decimal("43"), Decimal("53"))
LONGITUDE_RANGE = (Decimal("21"), Decimal("41"))
CHUNK = 2000
SIX_PLACES = Decimal("0.000001")


class CoordinatesFormatError(ValueError):
    """The file is not a coordinates file this tool can read (the CLI prints the message)"""


@dataclass(frozen=True)
class CoordinateRow:
    code: str
    latitude: Decimal
    longitude: Decimal


@dataclass(frozen=True)
class CoordinateCounts:
    updated: int = 0
    unchanged: int = 0
    unknown: int = 0         # a code that is no place of the database
    ignored: int = 0         # a place of a level that has no coordinates


def in_ukraine(latitude: Decimal, longitude: Decimal) -> bool:
    return LATITUDE_RANGE[0] <= latitude <= LATITUDE_RANGE[1] and LONGITUDE_RANGE[0] <= longitude <= LONGITUDE_RANGE[1]


def _open_text(path: Path) -> TextIO:
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")


def read_coordinates_csv(path: Path) -> List[CoordinateRow]:
    rows: List[CoordinateRow] = []
    seen = set()
    with _open_text(path) as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CSV_COLUMNS:
            raise CoordinatesFormatError(f"the columns must be {', '.join(CSV_COLUMNS)}")
        for record in reader:
            code = record["code"]
            try:
                latitude = Decimal(record["latitude"]).quantize(SIX_PLACES)
                longitude = Decimal(record["longitude"]).quantize(SIX_PLACES)
            except InvalidOperation as exc:
                raise CoordinatesFormatError(f"code {code}: not a number") from exc
            if code in seen:
                raise CoordinatesFormatError(f"code {code} appears twice")
            if not in_ukraine(latitude, longitude):
                raise CoordinatesFormatError(f"code {code}: the point is outside Ukraine")
            seen.add(code)
            rows.append(CoordinateRow(code=code, latitude=latitude, longitude=longitude))
    return rows


async def merge_coordinates(session_maker: SessionMaker, rows: List[CoordinateRow], file_name: str,
                            dry_run: bool) -> CoordinateCounts:
    """Set the coordinates of the listed codes. Per chunk the places are read and the read ends, then a transaction of
    its own writes (a write after a read of the same rows would answer error 1020 when the API changed one meanwhile);
    last, one transaction with the audit row and the event"""
    updated = unchanged = unknown = ignored = 0
    wanted: Dict[str, CoordinateRow] = {row.code: row for row in rows}
    codes = sorted(wanted)
    for start in range(0, len(codes), CHUNK):
        chunk = codes[start:start + CHUNK]
        async with session_maker() as session:
            found = (await session.exec(select_columns(Place.id, Place.code, Place.level, Place.latitude, Place.longitude)
                                        .where(col(Place.code).in_(chunk)))).all()
            changes = []
            for place_id, code, level, latitude, longitude in found:
                target = wanted[code or ""]
                if level not in COORDINATE_LEVELS:
                    ignored += 1
                elif latitude is not None and longitude is not None and \
                        Decimal(latitude).quantize(SIX_PLACES) == target.latitude and \
                        Decimal(longitude).quantize(SIX_PLACES) == target.longitude:
                    unchanged += 1
                else:
                    updated += 1
                    changes.append({"id": place_id, "latitude": target.latitude, "longitude": target.longitude})
            unknown += len(chunk) - len(found)
            await session.commit()                    # the read ends here: the write below starts its own transaction
        if changes and not dry_run:
            async with session_maker() as session:
                await session.exec(update(Place), params=changes)
                await session.commit()
    if updated and not dry_run:
        await _record(session_maker, file_name, updated)
    return CoordinateCounts(updated=updated, unchanged=unchanged, unknown=unknown, ignored=ignored)


async def _record(session_maker: SessionMaker, file_name: str, updated: int) -> None:
    async with session_maker() as session:
        await create_audit_log(session, AuditEvent.PLACE_COORDINATES,
                               params={"file_name": file_name, "updated_count": updated})
        await session.flush()
        publish_dictionary_changed(session, Dictionary.PLACES)
        await session.commit()
