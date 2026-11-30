"""Loads the static NYC subway and bus GTFS feeds into an in-memory, read-only dataset.

The subway is one feed. Buses come from several feeds (the MTA splits them by borough) that share
one stop id scheme, so their stops and routes are merged. Each bus feed is parsed independently,
in its own process, and the results are merged in the order the folders were given.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal

from .geometry import Coord, canonical_key, simplify
from .names import pretty_stop_name
from .patterns import DIRECTIONS

log = logging.getLogger("uvicorn.error")

# ~1.5 m at NYC latitude; invisible at any zoom the map allows, but removes ~70% of points.
SIMPLIFY_TOLERANCE_DEG = 1.5e-5
COORD_PRECISION = 6

# GTFS route_type for replacement shuttle buses that stand in for subway service. They are
# placeholders in these feeds, so they are skipped.
SHUTTLE_ROUTE_TYPE = "711"

Mode = Literal["subway", "bus"]


@dataclass(frozen=True, slots=True)
class Route:
    id: str
    mode: Mode
    group: str
    short_name: str
    long_name: str
    description: str
    color: str
    text_color: str
    sort_order: int
    is_express_variant: bool


@dataclass(frozen=True, slots=True)
class Transfer:
    to_station_id: str
    min_transfer_time: int  # seconds


@dataclass(frozen=True, slots=True)
class Station:
    id: str
    name: str
    lat: float
    lon: float
    route_ids: tuple[str, ...]
    transfers: tuple[Transfer, ...] = ()
    # Seconds the MTA gives to change trains inside this station (transfers.txt, a row from the
    # station to itself). None when the feed has no such row.
    in_station_transfer_s: int | None = None


@dataclass(frozen=True, slots=True)
class BusStop:
    id: str
    name: str
    lat: float
    lon: float
    route_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Line:
    route_id: str
    coords: tuple[Coord, ...]


@dataclass(slots=True)
class Dataset:
    routes: dict[str, Route] = field(default_factory=dict)
    stations: dict[str, Station] = field(default_factory=dict)
    bus_stops: dict[str, BusStop] = field(default_factory=dict)
    lines: list[Line] = field(default_factory=list)
    # (route id, "N" or "S") -> each distinct ordered list of station ids its trips call at.
    route_patterns: dict[tuple[str, str], list[tuple[str, ...]]] = field(default_factory=dict)


def _rows(path: Path):
    with path.open(newline="", encoding="utf-8-sig") as f:
        yield from csv.DictReader(f)


def _has_quote(f: BinaryIO, chunk_size: int = 1 << 24) -> bool:
    """Whether the rest of an open binary file contains a double quote. The position is restored."""
    start = f.tell()
    try:
        while chunk := f.read(chunk_size):
            if b'"' in chunk:
                return True
        return False
    finally:
        f.seek(start)


def _trips(
    path: Path, trip_route: Mapping[str, str], skip_routes: frozenset[str] = frozenset()
) -> Iterator[tuple[str, list[bytes]]]:
    """Each trip of stop_times.txt as (its route, its stop ids in order), trips of `skip_routes`
    left out. A stop id may still end with its line ending, if it is the last column of its line.

    This is the slowest step of a load: the file has millions of rows. It is kept cheap by:
    - splitting lines on commas as bytes instead of using the csv module (about 4x faster). One
      check per file confirms there are no quoted fields; if there are, the csv module is used;
    - doing almost nothing per row: a trip's rows are contiguous, so its route is looked up once
      per trip and its stops are gathered in a list that is handed over in one piece.
    """
    routes_by_trip = {t.encode(): r for t, r in trip_route.items()}

    with path.open("rb") as f:
        header = next(csv.reader([f.readline().decode("utf-8-sig")]))
        trip_col, stop_col = header.index("trip_id"), header.index("stop_id")
        needed = max(trip_col, stop_col) + 1

        rows: Iterable[list[bytes]]
        if _has_quote(f):
            text = io.TextIOWrapper(f, encoding="utf-8", newline="")
            rows = ([c.encode() for c in r] for r in csv.reader(text))
        else:
            rows = (line.split(b",", needed) for line in f)

        stops: list[bytes] = []
        last_trip: bytes | None = None
        route = ""
        skipped = True
        for fields in rows:
            trip = fields[trip_col]
            if trip != last_trip:
                if not trip.strip():  # blank line
                    continue
                if stops:
                    yield route, stops
                    stops = []
                last_trip = trip
                try:
                    route = routes_by_trip[trip]
                except KeyError:
                    raise ValueError(
                        f"{path.name} references unknown trip {trip.decode()!r}"
                    ) from None
                skipped = route in skip_routes
            if not skipped:
                stops.append(fields[stop_col])
        if stops:
            yield route, stops


def _scan_stop_times(
    path: Path,
    trip_route: Mapping[str, str],
    skip_routes: frozenset[str] = frozenset(),
    place_of_stop: Mapping[str, str] | None = None,
) -> dict[str, set[str]]:
    """Which routes call at each place, from stop_times.txt.

    The answer is only a few routes per stop, so each route's stops are gathered in a set, and
    "route -> stops" is turned into "place -> routes" afterwards, on distinct pairs only.

    `place_of_stop` maps a platform stop to its parent station; omit it when stops are the places.
    Trips of `skip_routes` are ignored.
    """
    route_stops: dict[str, set[bytes]] = defaultdict(set)
    for route, stops in _trips(path, trip_route, skip_routes):
        route_stops[route].update(stops)

    by_place: dict[str, set[str]] = defaultdict(set)
    for route, stop_ids in route_stops.items():
        for raw in stop_ids:
            stop = raw.decode().strip("\r\n")  # the last column of a line keeps its line ending
            by_place[place_of_stop[stop] if place_of_stop is not None else stop].add(route)
    return by_place


def _scan_patterns(
    path: Path, trip_route: Mapping[str, str], parent_station: Mapping[str, str]
) -> dict[tuple[str, str], list[tuple[str, ...]]]:
    """The distinct ordered lists of stations that trips call at, by (route, direction).

    The direction is the N or S at the end of a trip's platform ids. A pattern is kept once, in
    the order it is first met. Only a trip not yet seen is turned into station ids.
    """
    seen: set[tuple[str, tuple[bytes, ...]]] = set()
    found: dict[tuple[str, str], list[tuple[str, ...]]] = {}
    for route, stops in _trips(path, trip_route):
        key = (route, tuple(stops))
        if key in seen:
            continue
        seen.add(key)
        platforms = [raw.decode().strip("\r\n") for raw in stops]
        direction = platforms[0][-1:]
        if direction in DIRECTIONS:
            found.setdefault((route, direction), []).append(
                tuple(parent_station[p] for p in platforms)
            )
    return found


def _shape_routes(
    gtfs_dir: Path, keep: frozenset[str] | None = None
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """(trip id -> route id for every trip, shape id -> route ids), restricted to `keep` routes."""
    trip_route: dict[str, str] = {}
    shape_routes: dict[str, set[str]] = defaultdict(set)
    for t in _rows(gtfs_dir / "trips.txt"):
        trip_route[t["trip_id"]] = t["route_id"]
        if keep is None or t["route_id"] in keep:
            shape_routes[t["shape_id"]].add(t["route_id"])
    return trip_route, shape_routes


def _load_lines(gtfs_dir: Path, shape_routes: Mapping[str, set[str]]) -> list[Line]:
    """Simplified route geometry. A shape and its reverse become one line per route."""
    raw: dict[str, list[tuple[int, Coord]]] = defaultdict(list)
    for p in _rows(gtfs_dir / "shapes.txt"):
        if p["shape_id"] in shape_routes:
            raw[p["shape_id"]].append(
                (int(p["shape_pt_sequence"]), (float(p["shape_pt_lon"]), float(p["shape_pt_lat"])))
            )

    seen: set[tuple[str, tuple[Coord, ...]]] = set()
    lines: list[Line] = []
    for shape_id in sorted(raw):
        pts = [c for _, c in sorted(raw[shape_id])]
        pts = simplify(pts, SIMPLIFY_TOLERANCE_DEG)
        pts = [(round(x, COORD_PRECISION), round(y, COORD_PRECISION)) for x, y in pts]
        key = canonical_key(pts)
        for route_id in sorted(shape_routes[shape_id]):
            if (route_id, key) in seen:
                continue
            seen.add((route_id, key))
            lines.append(Line(route_id=route_id, coords=tuple(pts)))
    return lines


def _require_feed(gtfs_dir: Path) -> None:
    if not (gtfs_dir / "stops.txt").is_file():
        raise FileNotFoundError(f"No GTFS feed found in {gtfs_dir} (missing stops.txt)")


# --------------------------------------------------------------------------------------- subway

SUBWAY_GROUP = "Subway"


def _load_subway(gtfs_dir: Path, ds: Dataset) -> None:
    for r in _rows(gtfs_dir / "routes.txt"):
        short = r["route_short_name"]
        ds.routes[r["route_id"]] = Route(
            id=r["route_id"],
            mode="subway",
            group=SUBWAY_GROUP,
            short_name=short,
            long_name=r["route_long_name"],
            description=r["route_desc"],
            color=f"#{r['route_color']}",
            text_color=f"#{r['route_text_color']}",
            sort_order=int(r["route_sort_order"]),
            # 6X, 7X and FX are variants of a base line, drawn as diamonds by the MTA.
            is_express_variant=len(short) > 1 and short.endswith("X"),
        )

    stop_rows = list(_rows(gtfs_dir / "stops.txt"))
    platform_parent = {s["stop_id"]: s["parent_station"] for s in stop_rows if s["parent_station"]}

    transfers: dict[str, list[Transfer]] = defaultdict(list)
    in_station: dict[str, int] = {}
    for t in _rows(gtfs_dir / "transfers.txt"):
        seconds = int(t["min_transfer_time"] or 0)
        if t["from_stop_id"] == t["to_stop_id"]:  # a self-transfer is the time inside the station
            in_station[t["from_stop_id"]] = seconds
        else:
            transfers[t["from_stop_id"]].append(Transfer(t["to_stop_id"], seconds))

    trip_route, shape_routes = _shape_routes(gtfs_dir)
    station_routes = _scan_stop_times(
        gtfs_dir / "stop_times.txt", trip_route, place_of_stop=platform_parent
    )
    for s in stop_rows:
        if s["location_type"] != "1":
            continue
        ds.stations[s["stop_id"]] = Station(
            id=s["stop_id"],
            name=s["stop_name"],
            lat=float(s["stop_lat"]),
            lon=float(s["stop_lon"]),
            route_ids=tuple(
                sorted(station_routes.get(s["stop_id"], ()), key=lambda r: ds.routes[r].sort_order)
            ),
            transfers=tuple(sorted(transfers[s["stop_id"]], key=lambda t: t.to_station_id)),
            in_station_transfer_s=in_station.get(s["stop_id"]),
        )
    ds.lines.extend(_load_lines(gtfs_dir, shape_routes))
    ds.route_patterns = _scan_patterns(gtfs_dir / "stop_times.txt", trip_route, platform_parent)


# ------------------------------------------------------------------------------------------ bus

# Route id prefix -> (display group, position). Groups appear in this order in the UI.
_BUS_GROUPS: dict[str, tuple[str, int]] = {
    "M": ("Manhattan local", 0),
    "Q": ("Queens local", 1),
    "QM": ("Queens express", 2),
    "BX": ("Bronx local", 3),
    "BXM": ("Bronx express", 4),
    "B": ("Brooklyn local", 5),
    "BM": ("Brooklyn express", 6),
    "X": ("Brooklyn express", 6),  # Bay Ridge and Sea Gate express routes to Manhattan
    "S": ("Staten Island local", 7),
    "SIM": ("Staten Island express", 8),
}
OTHER_BUS_GROUP = ("Other bus", 99)
_ROUTE_ID = re.compile(r"^([A-Z]+)(\d+)")


def bus_group(route_id: str) -> tuple[str, int, int]:
    """(group name, group position, route number) used to group and order bus routes."""
    m = _ROUTE_ID.match(route_id)
    if not m:
        return (*OTHER_BUS_GROUP, 0)
    name, pos = _BUS_GROUPS.get(m.group(1), OTHER_BUS_GROUP)
    return name, pos, int(m.group(2))


@dataclass(frozen=True, slots=True)
class BusRouteRow:
    id: str
    short_name: str
    long_name: str
    description: str
    color: str
    text_color: str


@dataclass(slots=True)
class BusFeed:
    """One bus feed, parsed on its own. Plain data so it can cross a process boundary."""

    routes: dict[str, BusRouteRow] = field(default_factory=dict)
    stops: dict[str, tuple[str, float, float]] = field(default_factory=dict)  # id -> name, lat, lon
    stop_routes: dict[str, set[str]] = field(default_factory=dict)
    lines: list[Line] = field(default_factory=list)


def parse_bus_feed(gtfs_dir: Path) -> BusFeed:
    """Parse one bus feed. Only routes that have trips are kept, and shuttles are skipped.

    The borough feeds all list every route in routes.txt but only carry trips for their own, so
    "has trips" is what says a route belongs to this feed.
    """
    _require_feed(gtfs_dir)
    candidates = {
        r["route_id"]: r
        for r in _rows(gtfs_dir / "routes.txt")
        if r.get("route_type") != SHUTTLE_ROUTE_TYPE
    }
    trip_route, shape_routes = _shape_routes(gtfs_dir, keep=frozenset(candidates))
    with_trips = {r for routes in shape_routes.values() for r in routes}

    feed = BusFeed()
    feed.routes = {
        rid: BusRouteRow(
            id=rid,
            short_name=r["route_short_name"],
            long_name=r["route_long_name"],
            description=r["route_desc"],
            color=f"#{r['route_color']}",
            text_color=f"#{r['route_text_color']}",
        )
        for rid, r in candidates.items()
        if rid in with_trips
    }
    skip = frozenset(set(trip_route.values()) - set(feed.routes))
    feed.stop_routes = _scan_stop_times(gtfs_dir / "stop_times.txt", trip_route, skip_routes=skip)
    feed.stops = {
        s["stop_id"]: (s["stop_name"], float(s["stop_lat"]), float(s["stop_lon"]))
        for s in _rows(gtfs_dir / "stops.txt")
        if s["stop_id"] in feed.stop_routes
    }
    feed.lines = _load_lines(gtfs_dir, shape_routes)
    return feed


def _merge_bus_feeds(feeds: Sequence[BusFeed], ds: Dataset) -> None:
    """Combine parsed bus feeds into `ds`. Where feeds overlap, the earlier feed wins.

    A stop that appears in several feeds is one physical stop: the first feed that lists it sets
    its name and position, and the routes serving it are the union across feeds.
    """
    routes: dict[str, BusRouteRow] = {}
    stops: dict[str, tuple[str, float, float]] = {}
    stop_routes: dict[str, set[str]] = defaultdict(set)
    for feed in feeds:
        for rid, row in feed.routes.items():
            routes.setdefault(rid, row)
        for sid, record in feed.stops.items():
            stops.setdefault(sid, record)
        for sid, rids in feed.stop_routes.items():
            stop_routes[sid] |= rids

    # route ids are the only key the map uses, so refuse to mix them up with the subway's
    clash = routes.keys() & ds.routes.keys()
    if clash:
        raise ValueError(f"Bus route ids collide with subway route ids: {sorted(clash)}")

    first_sort_order = max((r.sort_order for r in ds.routes.values()), default=0) + 1
    ordered = sorted(routes, key=lambda rid: (*bus_group(rid)[1:], rid))
    for i, rid in enumerate(ordered):
        row = routes[rid]
        group, _, _ = bus_group(rid)
        if group == OTHER_BUS_GROUP[0]:
            log.warning("Bus route %s has no known group; listed under %r", rid, group)
        ds.routes[rid] = Route(
            id=rid,
            mode="bus",
            group=group,
            short_name=row.short_name,
            long_name=row.long_name,
            description=row.description,
            color=row.color,
            text_color=row.text_color,
            sort_order=first_sort_order + i,
            is_express_variant=False,
        )

    for sid, (name, lat, lon) in stops.items():
        ds.bus_stops[sid] = BusStop(
            id=sid,
            name=pretty_stop_name(name),
            lat=lat,
            lon=lon,
            route_ids=tuple(sorted(stop_routes[sid], key=lambda r: ds.routes[r].sort_order)),
        )

    seen: set[tuple[str, tuple[Coord, ...]]] = set()
    for feed in feeds:
        for line in feed.lines:
            key = (line.route_id, canonical_key(list(line.coords)))
            if key not in seen:
                seen.add(key)
                ds.lines.append(line)


def load_dataset(
    subway_dir: Path, bus_dirs: Sequence[Path] = (), *, workers: int | None = None
) -> Dataset:
    """Load the subway feed and any bus feeds.

    Bus feeds are parsed in parallel (one process each, up to `workers`; 1 means no processes).
    Earlier entries of `bus_dirs` win where feeds overlap, so list the primary feeds first.
    """
    _require_feed(subway_dir)
    for d in bus_dirs:
        _require_feed(d)

    ds = Dataset()
    _load_subway(subway_dir, ds)

    if bus_dirs:
        n = workers if workers is not None else min(len(bus_dirs), os.cpu_count() or 1)
        if n <= 1 or len(bus_dirs) == 1:
            feeds = [parse_bus_feed(d) for d in bus_dirs]
        else:
            with ProcessPoolExecutor(max_workers=n) as pool:
                feeds = list(pool.map(parse_bus_feed, bus_dirs))  # results keep input order
        _merge_bus_feeds(feeds, ds)
    return ds
