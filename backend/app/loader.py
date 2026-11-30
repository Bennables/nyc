"""Loads the GTFS feeds into Postgres: `uv run python -m app.loader`.

Parses both feeds, derives proximity links, then replaces the table contents in one transaction,
so readers see either the old dataset or the new one, never a mixture. Afterwards the Redis cache
is pointed at the new dataset version.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import psycopg

from . import cache, proximity
from .db import make_pool, migrate
from .gtfs import Dataset, load_dataset
from .proximity import Link, Place
from .settings import DEFAULT_BUS_DIRS, DEFAULT_GTFS_DIR, Settings

log = logging.getLogger("uvicorn.error")

_TABLES_IN_CLEAR_ORDER = (
    "proximity_link, line, bus_stop_route, bus_stop, route_pattern, "
    "subway_transfer, subway_station_route, subway_station, route"
)


@dataclass(frozen=True, slots=True)
class LoadReport:
    version: int
    counts: dict[str, int]
    stale_cache_keys_deleted: int | None  # None when Redis was not used
    timings: dict[str, float]  # seconds per phase


def _copy(
    cur: psycopg.Cursor, table: str, columns: Sequence[str], rows: Iterable[Sequence[object]]
) -> int:
    n = 0
    with cur.copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)
            n += 1
    return n


def _coords_json(coords: Sequence[tuple[float, float]]) -> str:
    return json.dumps([list(c) for c in coords], separators=(",", ":"))


def derive_links(ds: Dataset) -> list[Link]:
    places = [
        Place("subway", s.id, s.lat, s.lon, frozenset(s.route_ids)) for s in ds.stations.values()
    ] + [Place("bus", s.id, s.lat, s.lon, frozenset(s.route_ids)) for s in ds.bus_stops.values()]
    return proximity.compute_links(places)


def store(conn: psycopg.Connection, ds: Dataset, links: list[Link], version: int) -> dict[str, int]:
    """Replace the contents of every data table with `ds`, in the caller's transaction."""
    known = {("subway", i) for i in ds.stations} | {("bus", i) for i in ds.bus_stops}
    dangling = [
        lk
        for lk in links
        if (lk.from_mode, lk.from_id) not in known or (lk.to_mode, lk.to_id) not in known
    ]
    if dangling:  # no FK covers this table, so check it here
        raise ValueError(
            f"{len(dangling)} proximity links point at unknown places, e.g. {dangling[0]}"
        )

    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {_TABLES_IN_CLEAR_ORDER}")
        counts["route"] = _copy(
            cur,
            "route",
            ("id", "mode", "route_group", "short_name", "long_name", "description", "color",
             "text_color", "sort_order", "is_express_variant"),
            (
                (r.id, r.mode, r.group, r.short_name, r.long_name, r.description, r.color,
                 r.text_color, r.sort_order, r.is_express_variant)
                for r in ds.routes.values()
            ),
        )  # fmt: skip
        counts["subway_station"] = _copy(
            cur, "subway_station", ("id", "name", "lat", "lon", "in_station_transfer_s"),
            ((s.id, s.name, s.lat, s.lon, s.in_station_transfer_s) for s in ds.stations.values()),
        )  # fmt: skip
        counts["subway_station_route"] = _copy(
            cur, "subway_station_route", ("station_id", "route_id"),
            ((s.id, r) for s in ds.stations.values() for r in s.route_ids),
        )  # fmt: skip
        counts["subway_transfer"] = _copy(
            cur, "subway_transfer", ("from_station_id", "to_station_id", "min_transfer_time"),
            (
                (s.id, t.to_station_id, t.min_transfer_time)
                for s in ds.stations.values()
                for t in s.transfers
            ),
        )  # fmt: skip
        counts["bus_stop"] = _copy(
            cur, "bus_stop", ("id", "name", "lat", "lon"),
            ((s.id, s.name, s.lat, s.lon) for s in ds.bus_stops.values()),
        )  # fmt: skip
        counts["bus_stop_route"] = _copy(
            cur, "bus_stop_route", ("stop_id", "route_id"),
            ((s.id, r) for s in ds.bus_stops.values() for r in s.route_ids),
        )  # fmt: skip
        counts["route_pattern"] = _copy(
            cur, "route_pattern", ("route_id", "direction", "pattern_no", "position", "station_id"),
            (
                (route, direction, number, position, station)
                for (route, direction), patterns in ds.route_patterns.items()
                for number, pattern in enumerate(patterns)
                for position, station in enumerate(pattern)
            ),
        )  # fmt: skip
        counts["line"] = _copy(
            cur, "line", ("route_id", "coords"),
            ((ln.route_id, _coords_json(ln.coords)) for ln in ds.lines),
        )  # fmt: skip
        counts["proximity_link"] = _copy(
            cur, "proximity_link",
            ("from_mode", "from_id", "to_mode", "to_id", "distance_m", "walk_seconds"),
            (
                (lk.from_mode, lk.from_id, lk.to_mode, lk.to_id, lk.distance_m, lk.walk_seconds)
                for lk in links
            ),
        )  # fmt: skip
        params = {
            "radius_m": proximity.RADIUS_M,
            "detour_factor": proximity.DETOUR_FACTOR,
            "walk_speed_mps": proximity.WALK_SPEED_MPS,
        }
        cur.execute(
            "INSERT INTO dataset_meta (id, version, params) VALUES (true, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET version = EXCLUDED.version, "
            "loaded_at = now(), params = EXCLUDED.params",
            (version, json.dumps(params)),
        )
    return counts


def run(
    settings: Settings,
    subway_dir: Path,
    bus_dirs: Sequence[Path] = (),
    *,
    workers: int | None = None,
) -> LoadReport:
    timings: dict[str, float] = {}
    mark = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal mark
        now = time.perf_counter()
        timings[name] = now - mark
        mark = now

    ds = load_dataset(subway_dir, bus_dirs, workers=workers)
    lap("parse feeds")
    links = derive_links(ds)
    lap("derive links")
    version = time.time_ns() // 1_000_000  # ms since epoch: strictly increasing across loads

    pool = make_pool(settings, max_size=1)
    try:
        with pool.connection() as conn:
            if settings.db_schema:
                conn.execute(f"CREATE SCHEMA IF NOT EXISTS {settings.db_schema}")
                conn.commit()
            migrate(conn)
            with conn.transaction():
                counts = store(conn, ds, links, version)
    finally:
        pool.close()
    lap("write postgres")

    deleted: int | None = None
    client = cache.make_client(settings.redis_url)
    if client is not None:
        try:
            deleted = cache.publish_version(client, settings.cache_prefix, version)
        except (
            Exception
        ) as e:  # the data is already committed; a stale cache must not fail the load
            log.warning("Loaded, but could not update the Redis cache version: %s", e)
        finally:
            client.close()
    lap("update cache")
    return LoadReport(
        version=version, counts=counts, stale_cache_keys_deleted=deleted, timings=timings
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Load GTFS feeds into Postgres.")
    parser.add_argument("--subway-dir", type=Path, default=DEFAULT_GTFS_DIR)
    parser.add_argument(
        "--bus-dir",
        type=Path,
        action="append",
        help="a bus feed folder; repeat for several, earliest wins on conflicts. "
        "Default: every existing gtfs_bx, gtfs_b, gtfs_m, gtfs_q, gtfs_si and gtfs_busco folder.",
    )
    parser.add_argument(
        "--workers", type=int, help="parallel bus feed parsers (default: one per feed)"
    )
    args = parser.parse_args()

    candidates = args.bus_dir if args.bus_dir else list(DEFAULT_BUS_DIRS)
    bus_dirs = [d for d in candidates if (d / "stops.txt").is_file()]
    for d in candidates:
        if d not in bus_dirs:
            print(f"Skipping {d}: no feed found there.")
    if not bus_dirs:
        print("No bus feeds found; loading the subway only.")

    started = time.time()
    report = run(Settings(), args.subway_dir, bus_dirs, workers=args.workers)
    print(f"Loaded dataset version {report.version} in {time.time() - started:.1f}s")
    for table, n in report.counts.items():
        print(f"  {table:<22}{n:>9,}")
    print("  time by phase: " + ", ".join(f"{k} {v:.1f}s" for k, v in report.timings.items()))
    if report.stale_cache_keys_deleted is not None:
        print(
            f"  redis: cache now at version {report.version}, "
            f"{report.stale_cache_keys_deleted} stale keys removed"
        )


if __name__ == "__main__":
    main()
