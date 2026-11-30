"""Turns the rides a user picks into the legs of a commute (design document 15.8).

The user names, for each ride, a route and the two stations; this works out which way the train
goes, and the walk between one ride and the next. A pick the data cannot make sense of is
refused with a message that says what is wrong.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import psycopg

from . import repo
from .patterns import infer_direction

# What a change of train in one station takes, when the MTA's data has no figure for the station.
SAME_STATION_TRANSFER_S = 120
# No change of train takes less than this, whatever the data says: the MTA gives 0 seconds for
# stations where both trains use one platform, but the doors still open and the rider still steps
# across. Without a floor, a train leaving the second the other arrives would count as caught.
MIN_TRANSFER_S = 60


class CommuteError(ValueError):
    """The picks cannot make a commute. The text says why, for the user."""


def _check_ride(conn: psycopg.Connection, ride: dict[str, Any]) -> None:
    route = ride["route_id"]
    found = conn.execute("SELECT mode FROM route WHERE id = %s", (route,)).fetchone()
    if found is None:
        raise CommuteError(f"There is no route {route!r}.")
    if found["mode"] != "subway":
        raise CommuteError(f"Route {route} is not a subway line. Commutes are subway only for now.")
    for key in ("from_station_id", "to_station_id"):
        station = ride[key]
        if (
            conn.execute("SELECT 1 FROM subway_station WHERE id = %s", (station,)).fetchone()
            is None
        ):
            raise CommuteError(f"There is no subway station {station!r}.")
        served = conn.execute(
            "SELECT 1 FROM subway_station_route WHERE station_id = %s AND route_id = %s",
            (station, route),
        ).fetchone()
        if served is None:
            raise CommuteError(f"Route {route} does not stop at station {station}.")


def _direction(conn: psycopg.Connection, ride: dict[str, Any]) -> str:
    direction = infer_direction(
        repo.route_patterns(conn, ride["route_id"]),
        ride["route_id"],
        ride["from_station_id"],
        ride["to_station_id"],
    )
    if direction is None:
        raise CommuteError(
            f"Route {ride['route_id']} does not run from {ride['from_station_id']} to "
            f"{ride['to_station_id']} in one direction. Check the order of the stations."
        )
    return direction


def _walk_between(conn: psycopg.Connection, a: str, b: str) -> int:
    """Seconds to get from station `a` to station `b` to board the next train.

    The MTA's own figure when there is one (never under `MIN_TRANSFER_S`), else a walk worked out
    from the distance, else the commute is refused. Changing trains inside one station takes the
    station's own time, or `SAME_STATION_TRANSFER_S` if the data has none.
    """
    if a == b:
        row = conn.execute(
            "SELECT in_station_transfer_s FROM subway_station WHERE id = %s", (a,)
        ).fetchone()
        seconds = row["in_station_transfer_s"] if row else None
        return max(SAME_STATION_TRANSFER_S if seconds is None else seconds, MIN_TRANSFER_S)
    official = conn.execute(
        "SELECT min_transfer_time FROM subway_transfer "
        "WHERE from_station_id = %s AND to_station_id = %s",
        (a, b),
    ).fetchone()
    if official is not None:
        return max(official["min_transfer_time"], MIN_TRANSFER_S)
    nearby = conn.execute(
        "SELECT walk_seconds FROM proximity_link WHERE from_mode = 'subway' AND from_id = %s "
        "AND to_mode = 'subway' AND to_id = %s",
        (a, b),
    ).fetchone()
    if nearby is not None:
        return nearby["walk_seconds"]
    raise CommuteError(
        f"There is no known way to walk from station {a} to station {b}. "
        "Pick two rides that meet at one station, or give the walk in seconds."
    )


def build_legs(conn: psycopg.Connection, rides: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The legs for these rides: each ride with its direction, and a walk between every two.

    A ride may carry `transfer_walk_s`, the walk before it, which replaces the one worked out.
    """
    legs: list[dict[str, Any]] = []
    for i, ride in enumerate(rides):
        _check_ride(conn, ride)
        if i > 0:
            override = ride.get("transfer_walk_s")
            walk = (
                override
                if override is not None
                else _walk_between(conn, rides[i - 1]["to_station_id"], ride["from_station_id"])
            )
            legs.append({"kind": "walk", "walk_s": walk})
        legs.append(
            {
                "kind": "ride",
                "route_id": ride["route_id"],
                "from_station_id": ride["from_station_id"],
                "to_station_id": ride["to_station_id"],
                "direction": _direction(conn, ride),
            }
        )
    return legs
