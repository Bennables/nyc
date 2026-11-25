"""SQL queries behind the API. Each function takes an open connection (dict rows)."""

from __future__ import annotations

from typing import Any

import psycopg

from .schemas import BusStopOut, NearbyOut, RouteOut, StationOut, StopHit, SummaryOut, TransferOut

# Route ids serving a place, in display order. `{mode}`/`{id}` are SQL expressions, not user input.
_ROUTE_IDS = (
    "ARRAY(SELECT pr.route_id FROM place_route pr JOIN route r ON r.id = pr.route_id "
    "WHERE pr.mode = {mode} AND pr.place_id = {id} ORDER BY r.sort_order)"
)


def dataset_version(conn: psycopg.Connection) -> int | None:
    row = conn.execute("SELECT version FROM dataset_meta").fetchone()
    return row["version"] if row else None


def routes(conn: psycopg.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        'SELECT id, mode, route_group AS "group", short_name, long_name, description, color, '
        "text_color, is_express_variant FROM route ORDER BY sort_order"
    ).fetchall()
    return [RouteOut(**r).model_dump() for r in rows]


def _points(rows: list[dict[str, Any]], extra: tuple[str, ...]) -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": r["id"],
                "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
                "properties": {"id": r["id"], "name": r["name"], "route_ids": r["route_ids"]}
                | {k: r[k] for k in extra},
            }
            for r in rows
        ],
    }


def stations_geojson(conn: psycopg.Connection) -> dict[str, Any]:
    ids = _ROUTE_IDS.format(mode="'subway'", id="s.id")
    rows = conn.execute(
        f"SELECT s.id, s.name, s.lat, s.lon, {ids} AS route_ids, "
        "EXISTS (SELECT 1 FROM subway_transfer t WHERE t.from_station_id = s.id) AS has_transfers "
        "FROM subway_station s ORDER BY s.id"
    ).fetchall()
    return _points(rows, ("has_transfers",))


CELLS_PER_DEGREE = 20  # must match migration 0002_bus_stop_cells.sql


def bus_stops_cell_geojson(conn: psycopg.Connection, cell_x: int, cell_y: int) -> dict[str, Any]:
    """The bus stops inside one grid cell (see migration 0002), as GeoJSON points."""
    ids = _ROUTE_IDS.format(mode="'bus'", id="b.id")
    rows = conn.execute(
        f"SELECT b.id, b.name, b.lat, b.lon, {ids} AS route_ids FROM bus_stop b "
        "WHERE b.cell_x = %s AND b.cell_y = %s ORDER BY b.id",
        (cell_x, cell_y),
    ).fetchall()
    return _points(rows, ())


def bus_cell_extent(conn: psycopg.Connection) -> dict[str, int] | None:
    """The smallest and largest cell indexes that hold bus stops, or None if there are none."""
    row = conn.execute(
        "SELECT min(cell_x) AS min_x, max(cell_x) AS max_x, min(cell_y) AS min_y, "
        "max(cell_y) AS max_y FROM bus_stop"
    ).fetchone()
    return row if row and row["min_x"] is not None else None


def _like(text: str) -> str:
    """Escape LIKE wildcards so a search for '50%' means those characters."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_bus_stops(conn: psycopg.Connection, query: str, limit: int) -> list[StopHit]:
    """Stops whose name contains `query`, names that start with it first."""
    q = _like(query.strip().lower())
    ids = _ROUTE_IDS.format(mode="'bus'", id="b.id")
    rows = conn.execute(
        f"SELECT b.id, b.name, b.lat, b.lon, {ids} AS route_ids FROM bus_stop b "
        "WHERE lower(b.name) LIKE %(contains)s "
        "ORDER BY (lower(b.name) LIKE %(prefix)s) DESC, b.name, b.id LIMIT %(limit)s",
        {"contains": f"%{q}%", "prefix": f"{q}%", "limit": limit},
    ).fetchall()
    return [StopHit(**r) for r in rows]


def summary(conn: psycopg.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT (SELECT count(*) FROM route WHERE mode = 'subway') AS subway_routes, "
        "(SELECT count(*) FROM route WHERE mode = 'bus') AS bus_routes, "
        "(SELECT count(*) FROM subway_station) AS subway_stations, "
        "(SELECT count(*) FROM bus_stop) AS bus_stops"
    ).fetchone()
    return SummaryOut(**row).model_dump()


def _lines_geojson(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": r["coords"]},
                "properties": {"route_id": r["route_id"], "mode": r["mode"], "color": r["color"]},
            }
            for r in rows
        ],
    }


def subway_lines_geojson(conn: psycopg.Connection) -> dict[str, Any]:
    return _lines_geojson(
        conn.execute(
            "SELECT l.route_id, r.mode, r.color, l.coords FROM line l "
            "JOIN route r ON r.id = l.route_id WHERE r.mode = 'subway' ORDER BY l.id"
        ).fetchall()
    )


def subway_geometry(
    conn: psycopg.Connection,
) -> tuple[dict[str, tuple[float, float]], dict[str, list[list[tuple[float, float]]]]]:
    """Station positions by id, and each subway route's line shapes, for placing live trains."""
    stations = {
        r["id"]: (r["lon"], r["lat"])
        for r in conn.execute("SELECT id, lat, lon FROM subway_station").fetchall()
    }
    lines: dict[str, list[list[tuple[float, float]]]] = {}
    for r in conn.execute(
        "SELECT l.route_id, l.coords FROM line l JOIN route r ON r.id = l.route_id "
        "WHERE r.mode = 'subway' ORDER BY l.id"
    ).fetchall():
        lines.setdefault(r["route_id"], []).append([(x, y) for x, y in r["coords"]])
    return stations, lines


def bus_geometry(
    conn: psycopg.Connection,
) -> tuple[dict[str, list[list[tuple[float, float]]]], dict[str, str]]:
    """Each bus route's line shapes, and each bus route's group, for placing live buses."""
    lines: dict[str, list[list[tuple[float, float]]]] = {}
    for r in conn.execute(
        "SELECT l.route_id, l.coords FROM line l JOIN route r ON r.id = l.route_id "
        "WHERE r.mode = 'bus' ORDER BY l.id"
    ).fetchall():
        lines.setdefault(r["route_id"], []).append([(x, y) for x, y in r["coords"]])
    groups = {
        r["id"]: r["route_group"]
        for r in conn.execute("SELECT id, route_group FROM route WHERE mode = 'bus'").fetchall()
    }
    return lines, groups


def bus_group_names(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT route_group FROM route WHERE mode = 'bus' ORDER BY route_group"
    ).fetchall()
    return [r["route_group"] for r in rows]


def is_bus_route(conn: psycopg.Connection, route_id: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM route WHERE id = %s AND mode = 'bus'", (route_id,)).fetchone()
        is not None
    )


def bus_route_lines_geojson(conn: psycopg.Connection, route_id: str) -> dict[str, Any]:
    """The line shapes of one bus route."""
    return _lines_geojson(
        conn.execute(
            "SELECT l.route_id, r.mode, r.color, l.coords FROM line l "
            "JOIN route r ON r.id = l.route_id WHERE l.route_id = %s ORDER BY l.id",
            (route_id,),
        ).fetchall()
    )


def is_bus_group(conn: psycopg.Connection, group: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM route WHERE route_group = %s AND mode = 'bus' LIMIT 1", (group,)
        ).fetchone()
        is not None
    )


def bus_group_lines_geojson(conn: psycopg.Connection, group: str) -> dict[str, Any]:
    """The line shapes of every route in one bus group (for example "Queens local")."""
    return _lines_geojson(
        conn.execute(
            "SELECT l.route_id, r.mode, r.color, l.coords FROM line l "
            "JOIN route r ON r.id = l.route_id WHERE r.mode = 'bus' AND r.route_group = %s "
            "ORDER BY r.sort_order, l.id",
            (group,),
        ).fetchall()
    )


def _nearby(conn: psycopg.Connection, mode: str, place_id: str) -> list[NearbyOut]:
    ids = _ROUTE_IDS.format(mode="l.to_mode", id="l.to_id")
    rows = conn.execute(
        f"SELECT l.to_mode AS mode, l.to_id AS id, p.name, p.lat, p.lon, l.distance_m, "
        f"l.walk_seconds AS min_transfer_time, {ids} AS route_ids "
        "FROM proximity_link l JOIN place p ON p.mode = l.to_mode AND p.id = l.to_id "
        "WHERE l.from_mode = %s AND l.from_id = %s ORDER BY l.distance_m, p.name, l.to_id",
        (mode, place_id),
    ).fetchall()
    return [NearbyOut(**r) for r in rows]


def station_detail(conn: psycopg.Connection, station_id: str) -> StationOut | None:
    row = conn.execute(
        "SELECT id, name, lat, lon FROM subway_station WHERE id = %s", (station_id,)
    ).fetchone()
    if row is None:
        return None
    ids = _ROUTE_IDS.format(mode="'subway'", id="%s")
    route_ids = conn.execute(f"SELECT {ids} AS route_ids", (station_id,)).fetchone()["route_ids"]
    t_ids = _ROUTE_IDS.format(mode="'subway'", id="t.to_station_id")
    transfers = conn.execute(
        f"SELECT t.to_station_id AS station_id, s.name AS station_name, t.min_transfer_time, "
        f"{t_ids} AS route_ids FROM subway_transfer t "
        "JOIN subway_station s ON s.id = t.to_station_id "
        "WHERE t.from_station_id = %s ORDER BY t.to_station_id",
        (station_id,),
    ).fetchall()
    return StationOut(
        **row,
        route_ids=route_ids,
        transfers=[TransferOut(**t) for t in transfers],
        nearby=_nearby(conn, "subway", station_id),
    )


def bus_stop_detail(conn: psycopg.Connection, stop_id: str) -> BusStopOut | None:
    row = conn.execute(
        "SELECT id, name, lat, lon FROM bus_stop WHERE id = %s", (stop_id,)
    ).fetchone()
    if row is None:
        return None
    ids = _ROUTE_IDS.format(mode="'bus'", id="%s")
    route_ids = conn.execute(f"SELECT {ids} AS route_ids", (stop_id,)).fetchone()["route_ids"]
    return BusStopOut(**row, route_ids=route_ids, nearby=_nearby(conn, "bus", stop_id))


def route_patterns(
    conn: psycopg.Connection, route_id: str | None = None
) -> dict[tuple[str, str], list[tuple[str, ...]]]:
    """Each subway route's patterns by direction: the station ids that trips call at, in order.
    Only `route_id`'s when it is given."""
    found: dict[tuple[str, str], dict[int, list[str]]] = {}
    for r in conn.execute(
        "SELECT route_id, direction, pattern_no, station_id FROM route_pattern "
        "WHERE %s::text IS NULL OR route_id = %s "
        "ORDER BY route_id, direction, pattern_no, position",
        (route_id, route_id),
    ):
        found.setdefault((r["route_id"], r["direction"]), {}).setdefault(
            r["pattern_no"], []
        ).append(r["station_id"])
    return {key: [tuple(p) for p in by_number.values()] for key, by_number in found.items()}
