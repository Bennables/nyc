"""Loads the static NYC subway GTFS feed into an in-memory, read-only dataset."""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .geometry import Coord, canonical_key, simplify
from .names import pretty_stop_name

# ~1.5 m at NYC latitude; invisible at any zoom the map allows, but removes ~70% of points.
SIMPLIFY_TOLERANCE_DEG = 1.5e-5
COORD_PRECISION = 6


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


def _rows(path: Path):
    with path.open(newline="", encoding="utf-8-sig") as f:
        yield from csv.DictReader(f)


SUBWAY_GROUP = "Subway"

# Bus route id prefix -> (display group, position). Express routes end in "M" (to Manhattan).
_BUS_GROUPS: dict[str, tuple[str, int]] = {
    "Q": ("Queens local", 0),
    "QM": ("Queens express", 1),
    "BX": ("Bronx local", 2),
    "BXM": ("Bronx express", 3),
    "B": ("Brooklyn local", 4),
    "BM": ("Brooklyn express", 5),
}
_ROUTE_ID = re.compile(r"^([A-Z]+)(\d+)")


def _load_subway_routes(gtfs_dir: Path) -> dict[str, Route]:
    routes: dict[str, Route] = {}
    for r in _rows(gtfs_dir / "routes.txt"):
        short = r["route_short_name"]
        routes[r["route_id"]] = Route(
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
    return routes


def _load_bus_routes(gtfs_dir: Path, first_sort_order: int) -> dict[str, Route]:
    parsed = []
    for r in _rows(gtfs_dir / "routes.txt"):
        m = _ROUTE_ID.match(r["route_id"])
        if not m or m.group(1) not in _BUS_GROUPS:
            raise ValueError(f"Unrecognised bus route id {r['route_id']!r}")
        group, group_pos = _BUS_GROUPS[m.group(1)]
        parsed.append((group_pos, int(m.group(2)), r["route_id"], group, r))
    parsed.sort(key=lambda p: p[:3])

    return {
        r["route_id"]: Route(
            id=r["route_id"],
            mode="bus",
            group=group,
            short_name=r["route_short_name"],
            long_name=r["route_long_name"],
            description=r["route_desc"],
            color=f"#{r['route_color']}",
            text_color=f"#{r['route_text_color']}",
            sort_order=first_sort_order + i,
            is_express_variant=False,
        )
        for i, (_, _, _, group, r) in enumerate(parsed)
    }


def _routes_by_place(
    gtfs_dir: Path, place_of_stop: Mapping[str, str] | None = None
) -> dict[str, set[str]]:
    """Which routes call at each place, from stop_times.

    `place_of_stop` maps a platform stop to its parent station; omit it when stops are the places.
    Uses plain csv.reader with column indexes: stop_times is >1M rows and DictReader is ~2x slower.
    """
    trip_route = {t["trip_id"]: t["route_id"] for t in _rows(gtfs_dir / "trips.txt")}
    by_place: dict[str, set[str]] = defaultdict(set)
    with (gtfs_dir / "stop_times.txt").open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader)
        trip_col, stop_col = header.index("trip_id"), header.index("stop_id")
        for row in reader:
            stop = row[stop_col]
            place = place_of_stop[stop] if place_of_stop is not None else stop
            by_place[place].add(trip_route[row[trip_col]])
    return by_place


def _load_lines(gtfs_dir: Path) -> list[Line]:
    shape_routes: dict[str, set[str]] = defaultdict(set)
    for t in _rows(gtfs_dir / "trips.txt"):
        shape_routes[t["shape_id"]].add(t["route_id"])

    raw: dict[str, list[tuple[int, Coord]]] = defaultdict(list)
    for p in _rows(gtfs_dir / "shapes.txt"):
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


def _load_subway(gtfs_dir: Path, ds: Dataset) -> None:
    ds.routes.update(_load_subway_routes(gtfs_dir))
    stop_rows = list(_rows(gtfs_dir / "stops.txt"))
    platform_parent = {s["stop_id"]: s["parent_station"] for s in stop_rows if s["parent_station"]}

    transfers: dict[str, list[Transfer]] = defaultdict(list)
    for t in _rows(gtfs_dir / "transfers.txt"):
        if t["from_stop_id"] != t["to_stop_id"]:  # self-transfers only encode in-station time
            transfers[t["from_stop_id"]].append(
                Transfer(t["to_stop_id"], int(t["min_transfer_time"] or 0))
            )

    station_routes = _routes_by_place(gtfs_dir, platform_parent)
    ds.stations.update(
        {
            s["stop_id"]: Station(
                id=s["stop_id"],
                name=s["stop_name"],
                lat=float(s["stop_lat"]),
                lon=float(s["stop_lon"]),
                route_ids=tuple(
                    sorted(station_routes[s["stop_id"]], key=lambda r: ds.routes[r].sort_order)
                ),
                transfers=tuple(sorted(transfers[s["stop_id"]], key=lambda t: t.to_station_id)),
            )
            for s in stop_rows
            if s["location_type"] == "1"
        }
    )
    ds.lines.extend(_load_lines(gtfs_dir))


def _load_bus(gtfs_dir: Path, ds: Dataset) -> None:
    first_sort_order = max((r.sort_order for r in ds.routes.values()), default=0) + 1
    bus_routes = _load_bus_routes(gtfs_dir, first_sort_order)
    clash = bus_routes.keys() & ds.routes.keys()
    if clash:  # route ids are the only key the map uses, so fail loudly rather than mix feeds
        raise ValueError(f"Bus route ids collide with subway route ids: {sorted(clash)}")
    ds.routes.update(bus_routes)

    stop_routes = _routes_by_place(gtfs_dir)
    ds.bus_stops.update(
        {
            s["stop_id"]: BusStop(
                id=s["stop_id"],
                name=pretty_stop_name(s["stop_name"]),
                lat=float(s["stop_lat"]),
                lon=float(s["stop_lon"]),
                route_ids=tuple(
                    sorted(stop_routes[s["stop_id"]], key=lambda r: ds.routes[r].sort_order)
                ),
            )
            for s in _rows(gtfs_dir / "stops.txt")
        }
    )
    ds.lines.extend(_load_lines(gtfs_dir))


def load_dataset(subway_dir: Path, bus_dir: Path | None = None) -> Dataset:
    _require_feed(subway_dir)
    ds = Dataset()
    _load_subway(subway_dir, ds)
    if bus_dir is not None:
        _require_feed(bus_dir)
        _load_bus(bus_dir, ds)
    return ds
