"""Development tool: settlement coordinates from Wikidata (CC0), for the codes of the codifier snapshot.

    python -m tools.places.wikidata_coordinates <snapshot.csv.gz> <out.csv.gz> [--cache-dir DIR] [--property P9435]
        [--links data/places/wikidata-links.csv] [--base <coordinates.csv.gz>]

Wikidata's property P9435 ("KATOTTH ID") holds the KATOTTG code of an item; P625 is its coordinate. One query per
oblast (the first four characters of a code), at the pace the query service allows (it answers 429 with a pause, and
rate-limits to about one request a minute during an outage): the answers are kept in --cache-dir, so a run that
stops is continued by running it again. Only the codes of the snapshot that belong to a settlement or a city district
are kept; a code whose items disagree by more than 0.001 degree is left out (not guessed); a point shared by codes of
different hromadas is left out (a placeholder); a coordinate outside Ukraine's bounding box is left out. Needs internet, never runs on a server. No personal data is sent: the
User-Agent names the tool.

--links: a CSV (code, item, note) that ties a code to a Wikidata item by hand, for items that have a coordinate but
no P9435 (the districts of Kyiv); the coordinate of the item is read in one query and goes through the same rules.
--base: start from a coordinates file this tool wrote instead of asking every oblast again (only the links are
asked), so an earlier file plus the links is reproduced exactly.
"""
import argparse
import csv
import gzip
import io
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import requests

from app.backend.enums.general import PlaceLevel
from app.backend.services.places.codifier import read_codifier_csv
from app.backend.services.places.coordinates import CSV_COLUMNS, in_ukraine, read_coordinates_csv

ENDPOINT = "https://query.wikidata.org/sparql"
USER_AGENT = "watch-web-places-tool/1.0"
POINT = re.compile(r"^Point\(\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*\)$")
AGREE = Decimal("0.001")
RETRIES = 10
MAX_WAIT_SECONDS = 1200.0
QUERY = """SELECT ?code ?coord WHERE {{
  ?item wdt:{prop} ?code .
  FILTER(STRSTARTS(?code, "{prefix}"))
  ?item wdt:P625 ?coord .
}}"""
LINK_QUERY = """SELECT ?item ?coord WHERE {{
  VALUES ?item {{ {items} }}
  ?item wdt:P625 ?coord .
}}"""
ITEM = re.compile(r"^Q[1-9][0-9]*$")
ENTITY = "http://www.wikidata.org/entity/"
LINK_COLUMNS = ("code", "item", "note")


def fetch(query: str, pause_seconds: float) -> str:
    """The CSV answer of one query; waits and retries when the service says to (requests is a development dependency;
    the query service refused the standard library's urllib with a long ban while it answered requests)"""
    for attempt in range(1, RETRIES + 1):
        try:
            answer = requests.get(ENDPOINT, params={"query": query},
                                  headers={"User-Agent": USER_AGENT, "Accept": "text/csv"}, timeout=180)
        except (requests.ConnectionError, requests.Timeout) as exc:
            wait = pause_seconds
            print(f"  {type(exc).__name__}, waiting {wait:.0f} s (attempt {attempt}/{RETRIES})", file=sys.stderr)
        else:
            if answer.status_code == 200:
                return answer.text
            if answer.status_code not in (429, 500, 502, 503, 504):
                answer.raise_for_status()
            wait = min(float(answer.headers.get("Retry-After") or 0) or pause_seconds, MAX_WAIT_SECONDS)
            print(f"  HTTP {answer.status_code}, waiting {wait:.0f} s (attempt {attempt}/{RETRIES})", file=sys.stderr)
        time.sleep(wait)
    raise RuntimeError("the query service did not answer")


def parse_answer(text: str) -> List[Tuple[str, Decimal, Decimal]]:
    found: List[Tuple[str, Decimal, Decimal]] = []
    for record in csv.DictReader(io.StringIO(text)):
        match = POINT.match(record["coord"])
        if match is None:
            continue
        found.append((record["code"], Decimal(match.group(2)), Decimal(match.group(1))))      # Point(lon lat)
    return found


def read_links(path: Path) -> Dict[str, List[str]]:
    """Wikidata item -> the codes tied to it by hand (one code is tied to one item)"""
    links: Dict[str, List[str]] = {}
    seen: Set[str] = set()
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != LINK_COLUMNS:
            raise ValueError(f"{path}: the columns must be {', '.join(LINK_COLUMNS)}")
        for record in reader:
            code, item = record["code"], record["item"]
            if not ITEM.match(item) or code in seen:
                raise ValueError(f"{path}: a bad or repeated link {code} {item}")
            seen.add(code)
            links.setdefault(item, []).append(code)
    return links


def parse_link_answer(text: str, links: Dict[str, List[str]]) -> List[Tuple[str, Decimal, Decimal]]:
    """The coordinates of the linked items as (code, latitude, longitude), one per code tied to the item"""
    found: List[Tuple[str, Decimal, Decimal]] = []
    for record in csv.DictReader(io.StringIO(text)):
        match = POINT.match(record["coord"])
        item = record["item"].removeprefix(ENTITY)
        if match is None or item not in links:
            continue
        for code in links[item]:
            found.append((code, Decimal(match.group(2)), Decimal(match.group(1))))      # Point(lon lat)
    return found


def eligible_codes(snapshot: Path) -> Dict[str, Optional[str]]:
    """The codes of the settlements and city districts of the snapshot, each with the code of the hromada it is in
    (None: it is in none, like a district of Kyiv)"""
    rows = {row.code: row for row in read_codifier_csv(snapshot)}

    def hromada_of(code: str) -> Optional[str]:
        parent = rows[code].parent_code
        while parent is not None:
            if rows[parent].level is PlaceLevel.HROMADA:
                return parent
            parent = rows[parent].parent_code
        return None

    return {code: hromada_of(code) for code, row in rows.items()
            if row.level in (PlaceLevel.SETTLEMENT, PlaceLevel.CITY_DISTRICT)}


def settle(found: List[Tuple[str, Decimal, Decimal]], hromadas: Dict[str, Optional[str]]
           ) -> Tuple[Dict[str, Tuple[Decimal, Decimal]], int, int, int]:
    """One coordinate per code: (coordinates, codes dropped because their items disagree, dropped outside Ukraine,
    dropped because the point is shared by codes of different hromadas: it is a placeholder, not a place)"""
    by_code: Dict[str, List[Tuple[Decimal, Decimal]]] = {}
    for code, latitude, longitude in found:
        if code in hromadas:
            by_code.setdefault(code, []).append((latitude, longitude))
    settled: Dict[str, Tuple[Decimal, Decimal]] = {}
    disagree = outside = 0
    for code, points in by_code.items():
        first = points[0]
        if any(abs(p[0] - first[0]) > AGREE or abs(p[1] - first[1]) > AGREE for p in points):
            disagree += 1
        elif not in_ukraine(first[0], first[1]):
            outside += 1
        else:
            settled[code] = (first[0].quantize(Decimal("0.000001")), first[1].quantize(Decimal("0.000001")))
    sharing: Dict[Tuple[Decimal, Decimal], Set[Optional[str]]] = {}
    for code, point in settled.items():
        sharing.setdefault(point, set()).add(hromadas[code])
    shared = {code for code, point in settled.items() if len(sharing[point]) > 1}
    for code in shared:
        del settled[code]
    return settled, disagree, outside, len(shared)


def write_coordinates_csv(settled: Dict[str, Tuple[Decimal, Decimal]], path: Path) -> None:
    """code, latitude, longitude, sorted by code, UTF-8, LF; gzip without a name or time: the same data, the same bytes"""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    writer.writerows([code, f"{point[0]:.6f}", f"{point[1]:.6f}"] for code, point in sorted(settled.items()))
    data = buffer.getvalue().encode("utf-8")
    path.write_bytes(gzip.compress(data, compresslevel=9, mtime=0) if path.suffix == ".gz" else data)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Settlement coordinates from Wikidata for the codes of a snapshot")
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cache-dir", type=Path, default=None, help="keep every answer here; a rerun reuses them")
    parser.add_argument("--property", default="P9435", help="the Wikidata property of the KATOTTG code")
    parser.add_argument("--pause", type=float, default=65.0, help="seconds to wait between queries and after a refusal")
    parser.add_argument("--links", type=Path, default=None, help="codes tied to Wikidata items by hand (code,item,note)")
    parser.add_argument("--base", type=Path, default=None, help="a coordinates file of this tool to start from")
    args = parser.parse_args(argv)

    codes = eligible_codes(args.snapshot)
    prefixes = [] if args.base is not None else sorted({code[:4] for code in codes})
    if args.cache_dir is not None:
        args.cache_dir.mkdir(parents=True, exist_ok=True)
    found: List[Tuple[str, Decimal, Decimal]] = []
    asked = False
    for prefix in prefixes:
        cached = args.cache_dir / f"{prefix}.csv" if args.cache_dir is not None else None
        if cached is not None and cached.exists():
            text = cached.read_text(encoding="utf-8")
        else:
            if asked:
                time.sleep(args.pause)
            text = fetch(QUERY.format(prop=args.property, prefix=prefix), args.pause)
            asked = True
            if cached is not None:
                cached.write_text(text, encoding="utf-8")
        part = parse_answer(text)
        found.extend(part)
        print(f"{prefix}: {len(part)} answers")
    if args.base is not None:
        found.extend((row.code, row.latitude, row.longitude) for row in read_coordinates_csv(args.base))
        print(f"base {args.base.name}: {len(found)} coordinates")
    if args.links is not None:
        links = read_links(args.links)
        unknown = sorted(code for item_codes in links.values() for code in item_codes if code not in codes)
        if unknown:
            raise ValueError(f"linked codes that are no settlement or city district of the snapshot: {unknown}")
        if asked:
            time.sleep(args.pause)
        items = " ".join(f"wd:{item}" for item in sorted(links))
        part = parse_link_answer(fetch(LINK_QUERY.format(items=items), args.pause), links)
        found.extend(part)
        print(f"links {args.links.name}: {len(part)} answers for {sum(len(c) for c in links.values())} codes")
    settled, disagree, outside, shared = settle(found, codes)
    write_coordinates_csv(settled, args.output)
    print(f"codes in the snapshot with a place level: {len(codes)}; with a coordinate: {len(settled)}; "
          f"dropped, items disagree: {disagree}; dropped, outside Ukraine: {outside}; "
          f"dropped, point shared by hromadas: {shared}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
