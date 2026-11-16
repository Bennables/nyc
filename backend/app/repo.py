"""SQL queries behind the API. Each function takes an open connection (dict rows)."""

from __future__ import annotations

from typing import Any

import psycopg

from .schemas import BusStopOut, NearbyOut, RouteOut, StationOut, TransferOut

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


def bus_stops_geojson(conn: psycopg.Connection) -> dict[str, Any]:
    ids = _ROUTE_IDS.format(mode="'bus'", id="b.id")
    rows = conn.execute(
        f"SELECT b.id, b.name, b.lat, b.lon, {ids} AS route_ids FROM bus_stop b ORDER BY b.id"
    ).fetchall()
    return _points(rows, ())


def lines_geojson(conn: psycopg.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT l.route_id, r.mode, r.color, l.coords FROM line l "
        "JOIN route r ON r.id = l.route_id ORDER BY l.id"
    ).fetchall()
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


def _nearby(conn: psycopg.Connection, mode: str, place_id: str) -> list[NearbyOut]:
    ids = _ROUTE_IDS.format(mode="l.to_mode", id="l.to_id")
    rows = conn.execute(
        f"SELECT l.to_mode AS mode, l.to_id AS id, p.name, l.distance_m, "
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
