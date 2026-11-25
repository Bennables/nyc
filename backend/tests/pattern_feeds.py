"""Builder for tiny synthetic subway feeds that exercise stop patterns (spec 15.3).

A trip is `(route_id, trip_id, direction, stations)`: `direction` is "N" or "S", and `stations`
are parent station ids in the order the trip calls at them. The builder writes the platform ids
(`<station>N` / `<station>S` unless `platforms` says otherwise) into stop_times.txt, in the same
column order as the real MTA feed, and one trip after the other (a trip's rows are contiguous).
"""

from __future__ import annotations

import csv
from collections.abc import Mapping, Sequence
from pathlib import Path

Trip = tuple[str, str, str, Sequence[str]]  # route id, trip id, "N" | "S", parent station ids


def _write(path: Path, header: list[str], rows: list[list[object]], *, quote=False, eol="\n"):
    mode = csv.QUOTE_ALL if quote else csv.QUOTE_MINIMAL
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, quoting=mode, lineterminator=eol)
        w.writerow(header)
        w.writerows(rows)


def pattern_feed(
    root: Path,
    trips: Sequence[Trip],
    *,
    name: str = "subway",
    extra_routes: Sequence[str] = (),
    extra_stations: Sequence[str] = (),
    platforms: Mapping[str, Mapping[str, str]] | None = None,  # station -> {"N": id, "S": id}
    direction_ids: Mapping[str, str] | None = None,  # "N"/"S" -> trips.txt direction_id
    quote: bool = False,
    eol: str = "\n",
) -> Path:
    """Write a subway feed folder under `root` and return it.

    Routes are the routes of `trips` (in order of first appearance) then `extra_routes`, which
    have no trips. Stations are those of `trips` then `extra_stations`.
    """
    platforms = platforms or {}
    direction_ids = direction_ids or {"N": "0", "S": "1"}

    routes = list(dict.fromkeys([t[0] for t in trips] + list(extra_routes)))
    stations = list(dict.fromkeys([s for t in trips for s in t[3]] + list(extra_stations)))

    def platform(station: str, direction: str) -> str:
        return platforms.get(station, {}).get(direction, f"{station}{direction}")

    d = root / name
    d.mkdir(parents=True)
    _write(
        d / "routes.txt",
        ["route_id", "route_short_name", "route_long_name", "route_desc", "route_color",
         "route_text_color", "route_sort_order"],
        [[r, r, f"{r} line", "desc", "0062CF", "FFFFFF", i + 1] for i, r in enumerate(routes)],
    )  # fmt: skip

    stop_rows: list[list[object]] = []
    for i, s in enumerate(stations):
        lat, lon = 40.7 + i * 0.001, -73.9
        stop_rows.append([s, f"Station {s}", lat, lon, 1, ""])
        for direction in "NS":
            stop_rows.append([platform(s, direction), f"Station {s}", lat, lon, "", s])
    _write(
        d / "stops.txt",
        ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station"],
        stop_rows,
    )
    transfer_cols = ["from_stop_id", "to_stop_id", "transfer_type", "min_transfer_time"]
    _write(d / "transfers.txt", transfer_cols, [])

    _write(
        d / "trips.txt",
        ["route_id", "trip_id", "service_id", "trip_headsign", "direction_id", "shape_id"],
        [[r, t, "Weekday", "Somewhere", direction_ids[dr], "sh"] for r, t, dr, _ in trips],
    )

    time_rows: list[list[object]] = []
    for _, trip_id, direction, stops in trips:
        for seq, station in enumerate(stops, start=1):
            clock = f"08:{seq:02d}:00"
            time_rows.append([trip_id, platform(station, direction), clock, clock, seq])
    _write(
        d / "stop_times.txt",
        ["trip_id", "stop_id", "arrival_time", "departure_time", "stop_sequence"],
        time_rows,
        quote=quote,
        eol=eol,
    )
    _write(d / "shapes.txt", ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
           [["sh", 40.7, -73.9, 1], ["sh", 40.71, -73.9, 2]])  # fmt: skip
    return d
