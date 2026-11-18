"""Turns where the buses report themselves to be into records the map can animate.

Buses are simpler than trains: the Bus Time feed gives each bus's position, so no stop has to be
looked up and no timetable read. The map still moves things along a path in proportion to time
(see app/trains.py), so a bus record has the same shape:

    {"id", "route", "bearing", "ts", "t0", "t1", "path"}

`path` runs from where the bus last reported to where it has just reported, along its route's
line, and the bus covers it between those two report times (`t0` and `t1`). `ts` is the time of
the newest report. A bus seen for the first time, one that has not moved, and one whose last
report is too old to join have a one-point path and do not move.

Both ends of the path are places the bus really was. Guessing where it is going next does worse:
buses stop and start too often, and on real feeds a bus carried forward at its last speed was
further from where it turned up (median 67 m) than one left standing where it was last seen
(36 m). So the browser draws buses a minute behind real time (see BUS_DELAY_S in the frontend),
which is long enough that it always has a real stretch to play.

Buses are split into groups, the same ones the sidebar lists ("Brooklyn local"). Each group has
its own stored state and its own stream, so a browser asks only for the groups it shows.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .realtime import BusObservation
from .segments import Coord, Polyline, distance_m, path_between

Record = dict[str, Any]

# A bus that moved less than this has not moved: it is GPS jitter.
MIN_MOVE_M = 5.0
# Two reports further apart in time than this are not joined, and faster than this is a jump in
# the position rather than a bus (about 55 mph, faster than any bus in the city goes).
MAX_GAP_S = 120
MAX_SPEED_MPS = 25.0
# The path along the line may be this many times the straight distance before it is judged to
# be the long way round (the line looping, say) and the straight line is used instead.
MAX_DETOUR = 2.5
MAX_AGE_S = 300  # a bus that has not reported for this long is left off the map


def group_slug(group: str) -> str:
    """The form of a group name used in Redis keys: brooklyn-local for Brooklyn local."""
    return re.sub(r"[^a-z0-9]+", "-", group.lower()).strip("-")


@dataclass(frozen=True, slots=True)
class BusNetwork:
    """The bus routes as buses need them: each route's line shapes and which group it is in."""

    lines: Mapping[str, Sequence[Polyline]]
    groups: Mapping[str, str]  # route id -> group name


def _length_m(path: Sequence[Sequence[float]]) -> float:
    return sum(distance_m(tuple(a), tuple(b)) for a, b in zip(path, path[1:], strict=False))  # type: ignore[arg-type]


def _between(lines: Sequence[Polyline], a: Coord, b: Coord) -> list[list[float]]:
    """The way from `a` to `b` along the route's line, or straight when that is a detour."""
    along = path_between(lines, a, b)
    if len(along) > 2 and _length_m(along) > MAX_DETOUR * distance_m(a, b) + MIN_MOVE_M:
        along = [a, b]
    return [list(p) for p in along]


def build_record(
    obs: BusObservation, network: BusNetwork, previous: Record | None, now: float
) -> Record | None:
    """The record for one bus, or None when it should not be on the map."""
    if obs.route_id not in network.groups or now - obs.timestamp > MAX_AGE_S:
        return None
    if previous is not None and previous["ts"] == obs.timestamp:
        return previous  # no new report: nothing to learn, and nothing to tell the browsers
    pos = (round(obs.lon, 5), round(obs.lat, 5))
    path: list[list[float]] = [list(pos)]
    t0 = obs.timestamp
    if previous is not None:
        last = (previous["path"][-1][0], previous["path"][-1][1])
        gap = obs.timestamp - previous["ts"]
        moved = distance_m(last, pos)
        if 0 < gap <= MAX_GAP_S and MIN_MOVE_M <= moved and moved / gap <= MAX_SPEED_MPS:
            path = _between(network.lines.get(obs.route_id, ()), last, pos)
            t0 = previous["ts"]
    return {
        "id": f"bus:{obs.vehicle_id}",
        "route": obs.route_id,
        "bearing": None if obs.bearing is None else round(obs.bearing),
        "ts": obs.timestamp,
        "t0": t0,
        "t1": obs.timestamp,
        "path": path,
    }


def build_groups(
    observations: Iterable[BusObservation],
    network: BusNetwork,
    previous: Mapping[str, Record],
    now: float,
) -> tuple[dict[str, dict[str, Record]], Counter[str]]:
    """Records for every bus, by group name, and a count of the buses left out and why."""
    by_group: dict[str, dict[str, Record]] = {g: {} for g in set(network.groups.values())}
    skipped: Counter[str] = Counter()
    for obs in observations:
        key = f"bus:{obs.vehicle_id}"
        record = build_record(obs, network, previous.get(key), now)
        if record is None:
            skipped["unknown route" if obs.route_id not in network.groups else "stale"] += 1
        else:
            by_group[network.groups[obs.route_id]][key] = record
    return by_group, skipped


def diff(
    previous: Mapping[str, Record], current: Mapping[str, Record]
) -> tuple[list[Record], list[str]]:
    """What changed in one group between two polls: the records to set and the ids to remove."""
    changed = [
        r
        for i, r in current.items()
        if i not in previous or previous[i]["ts"] != r["ts"] or previous[i]["route"] != r["route"]
    ]
    gone = [i for i in previous if i not in current]
    return changed, gone
