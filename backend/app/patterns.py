"""Which way a subway trip goes, worked out from the stations it calls at.

The static feed lists, for every trip, the stations it calls at in order. The distinct lists of a
route in one direction are its patterns: a local and an express make two, and so does each branch.
Two stations on a route are in a direction when some pattern of that direction has the first
before the second, so a commute only needs to say which stations it rides between.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

# (route id, direction "N" or "S") -> the patterns, each the station ids in order.
Patterns = Mapping[tuple[str, str], Sequence[Sequence[str]]]

DIRECTIONS = ("N", "S")


def _runs_forward(patterns: Sequence[Sequence[str]], a: str, b: str) -> bool:
    for pattern in patterns:
        stations = list(pattern)
        if a in stations and b in stations[stations.index(a) + 1 :]:
            return True
    return False


def infer_direction(
    patterns: Patterns, route_id: str, from_station: str, to_station: str
) -> str | None:
    """ "N" or "S" when `route_id` goes from `from_station` to `to_station` in one direction only.

    None when no direction does, when both do (a loop, or a route that visits the pair both ways
    round), and when the two stations are the same.
    """
    if from_station == to_station:
        return None
    fits = [
        d
        for d in DIRECTIONS
        if _runs_forward(patterns.get((route_id, d), ()), from_station, to_station)
    ]
    return fits[0] if len(fits) == 1 else None
