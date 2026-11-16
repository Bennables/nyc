"""Builders for tiny synthetic GTFS feeds, so loader rules can be tested without the real data."""

from __future__ import annotations

import csv
from pathlib import Path

ROUTE_COLS = [
    "route_id", "agency_id", "route_short_name", "route_long_name", "route_desc",
    "route_type", "route_url", "route_color", "route_text_color",
]  # fmt: skip


def _write(path: Path, header: list[str], rows: list[list[object]], *, quote=False, eol="\n"):
    mode = csv.QUOTE_ALL if quote else csv.QUOTE_MINIMAL
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, quoting=mode, lineterminator=eol)
        w.writerow(header)
        w.writerows(rows)


def bus_feed(
    root: Path,
    name: str,
    *,
    routes: list[tuple[str, str]],  # (route id, route_type); short name is the id
    trips: list[tuple[str, str, str]],  # (route id, trip id, shape id)
    stops: list[tuple[str, str, float, float]],  # (stop id, name, lat, lon)
    times: list[tuple[str, str]],  # (trip id, stop id), in order
    quote_times: bool = False,
    eol: str = "\n",
) -> Path:
    d = root / name
    d.mkdir(parents=True)
    _write(
        d / "routes.txt",
        ROUTE_COLS,
        [[r, "A", r, f"{r} long", f"{r} desc", t, "", "FF0000", "FFFFFF"] for r, t in routes],
    )
    _write(d / "trips.txt", ["route_id", "service_id", "trip_id", "shape_id"],
           [[r, "svc", t, s] for r, t, s in trips])  # fmt: skip
    _write(d / "stops.txt", ["stop_id", "stop_name", "stop_lat", "stop_lon"],
           [list(s) for s in stops])  # fmt: skip
    seq: dict[str, int] = {}
    rows = []
    for trip, stop in times:
        seq[trip] = seq.get(trip, 0) + 1
        rows.append([trip, "08:00:00", "08:00:00", stop, seq[trip]])
    _write(d / "stop_times.txt",
           ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"],
           rows, quote=quote_times, eol=eol)  # fmt: skip
    shape_ids = sorted({s for _, _, s in trips})
    _write(d / "shapes.txt", ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
           [[sid, 40.7 + i * 0.001, -73.9, 1] for i, sid in enumerate(shape_ids)]
           + [[sid, 40.7 + i * 0.001, -73.95, 2] for i, sid in enumerate(shape_ids)])  # fmt: skip
    return d


def subway_feed(root: Path) -> Path:
    """One station (S1, with platforms S1N and S1S) on a single route 'A'."""
    d = root / "subway"
    d.mkdir(parents=True)
    _write(d / "routes.txt",
           ["route_id", "route_short_name", "route_long_name", "route_desc", "route_color",
            "route_text_color", "route_sort_order"],
           [["A", "A", "A line", "desc", "0062CF", "FFFFFF", 1]])  # fmt: skip
    stop_cols = ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station"]
    _write(
        d / "stops.txt",
        stop_cols,
        [
            ["S1", "Station One", 40.7, -73.9, 1, ""],
            ["S1N", "Station One", 40.7, -73.9, "", "S1"],
            ["S1S", "Station One", 40.7, -73.9, "", "S1"],
        ],
    )
    transfer_cols = ["from_stop_id", "to_stop_id", "transfer_type", "min_transfer_time"]
    _write(d / "transfers.txt", transfer_cols, [["S1", "S1", 2, 180]])
    _write(d / "trips.txt", ["route_id", "trip_id", "shape_id"], [["A", "t1", "sh1"]])
    _write(d / "stop_times.txt", ["trip_id", "stop_id", "stop_sequence"],
           [["t1", "S1N", 1], ["t1", "S1S", 2]])  # fmt: skip
    _write(d / "shapes.txt", ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
           [["sh1", 40.7, -73.9, 1], ["sh1", 40.71, -73.9, 2]])  # fmt: skip
    return d
