"""Turns what a realtime feed says about a train into a record the map can animate.

A record describes one stretch of track and when the train covers it:

    {"id", "feed", "route", "dir", "cur", "seq", "from", "to", "t0", "t1", "path"}

`path` is the track from station `from` to station `to` as [[lon, lat], ...]. The train is at the
first point until `t0`, at the last point from `t1`, and in between it is on the path in
proportion to the time. A train standing at the end of its line, or one whose last station is
not known yet, has a one-point path and does not move.

`cur` and `seq` are the stop the vehicle reported and its stop number. The next poll uses them to
work out which station a moving train has just left, because the feed only names the stop it is
heading for.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .realtime import STOPPED_AT, Observation
from .segments import Coord, Polyline, path_between

Record = dict[str, Any]

# The shortest time a train takes between two stations, so a segment never has zero duration.
MIN_SEGMENT_S = 15
# A moving train whose arrival time is missing is assumed to be this long from its stop.
DEFAULT_SEGMENT_S = 60
# Timing differences smaller than this are not worth telling the browsers about.
TIME_TOLERANCE_S = 10


@dataclass(slots=True)
class Network:
    """The subway as the trains need it: where each station is and the shape of each route."""

    stations: Mapping[str, Coord]
    lines: Mapping[str, Sequence[Polyline]] = field(default_factory=dict)
    _paths: dict[tuple[str, str, str], list[Coord]] = field(
        default_factory=dict, init=False, repr=False
    )

    def station_of(self, stop_id: str) -> str | None:
        """The station a platform id belongs to ("H11S" is a platform of station "H11")."""
        if stop_id in self.stations:
            return stop_id
        if stop_id[:-1] in self.stations and stop_id[-1:] in ("N", "S"):
            return stop_id[:-1]
        return None

    def path(self, route_id: str, a: str, b: str) -> list[Coord]:
        key = (route_id, a, b)
        found = self._paths.get(key)
        if found is None:
            found = self._paths[key] = path_between(
                self.lines.get(route_id, ()), self.stations[a], self.stations[b]
            )
        return found


def _event_time(arrival: int | None, departure: int | None) -> int | None:
    return arrival if arrival is not None else departure


def build_record(
    feed: str, obs: Observation, network: Network, previous: Record | None
) -> Record | None:
    """The record for one train, or None when its stop is not a station we know."""
    cur = network.station_of(obs.stop_id)
    if cur is None:
        return None

    base: Record = {
        "id": f"{feed}:{obs.trip_id}",
        "feed": feed,
        "route": obs.route_id,
        "dir": obs.stop_id[-1] if obs.stop_id[-1:] in ("N", "S") else None,
        "cur": cur,
        "seq": obs.stop_sequence,
    }

    ahead = list(obs.upcoming)
    if obs.status == STOPPED_AT:
        # Standing at `cur`. The next stop is the first one ahead that is not this station.
        here = ahead[0] if ahead and network.station_of(ahead[0].stop_id) == cur else None
        following = [u for u in ahead if network.station_of(u.stop_id) != cur]
        nxt = network.station_of(following[0].stop_id) if following else None
        if not following or nxt is None:
            return base | {"from": cur, "to": cur, "t0": obs.timestamp, "t1": obs.timestamp,
                           "path": [list(network.stations[cur])]}  # fmt: skip
        leave = _event_time(here.departure, here.arrival) if here else None
        t0 = max(leave if leave is not None else obs.timestamp, obs.timestamp)
        arrive = _event_time(following[0].arrival, following[0].departure)
        t1 = max(arrive if arrive is not None else t0 + DEFAULT_SEGMENT_S, t0 + MIN_SEGMENT_S)
        return base | _segment(network, obs.route_id, cur, nxt, t0, t1)

    # Moving towards `cur`. Which station it left is not in the feed.
    heading = next((u for u in ahead if network.station_of(u.stop_id) == cur), None)
    t1 = _event_time(heading.arrival, heading.departure) if heading else None
    left, t0 = _left_station(previous, cur, obs)
    t0 = min(t0, (t1 if t1 is not None else t0 + DEFAULT_SEGMENT_S) - MIN_SEGMENT_S)
    t1 = max(t1 if t1 is not None else t0 + DEFAULT_SEGMENT_S, t0 + MIN_SEGMENT_S)
    if left is None or left == cur:
        return base | {"from": cur, "to": cur, "t0": t0, "t1": t1,
                       "path": [list(network.stations[cur])]}  # fmt: skip
    return base | _segment(network, obs.route_id, left, cur, t0, t1)


def _segment(network: Network, route: str, a: str, b: str, t0: int, t1: int) -> Record:
    return {
        "from": a,
        "to": b,
        "t0": t0,
        "t1": t1,
        "path": [list(p) for p in network.path(route, a, b)],
    }


def _left_station(previous: Record | None, cur: str, obs: Observation) -> tuple[str | None, int]:
    """The station a moving train most recently left, and when it left, if the last poll tells."""
    if previous is None:
        return None, obs.timestamp
    if previous["cur"] == cur and previous["seq"] == obs.stop_sequence:
        # Still on the same stretch as last time. Keep what was worked out then, unless last time
        # the train was standing at this very station (a status that cannot come back).
        if previous["from"] != cur:
            return previous["from"], previous["t0"]
        return None, obs.timestamp
    if previous["seq"] == obs.stop_sequence - 1:
        # It was at or heading for the stop just before this one, so it has now left that one.
        return previous["cur"], obs.timestamp
    return None, obs.timestamp


def _same(old: Record, new: Record) -> bool:
    """Whether the browsers need to hear about `new`, given they already have `old`."""
    return (
        old["route"] == new["route"]
        and old["from"] == new["from"]
        and old["to"] == new["to"]
        and abs(old["t0"] - new["t0"]) <= TIME_TOLERANCE_S
        and abs(old["t1"] - new["t1"]) <= TIME_TOLERANCE_S
    )


def diff(
    previous: Mapping[str, Record], current: Mapping[str, Record]
) -> tuple[list[Record], list[str]]:
    """What changed between two polls of one feed: the records to set and the ids to remove.

    A train whose record is not meaningfully different keeps its old record, so the stored copy
    and what the browsers hold stay identical.
    """
    changed = [r for i, r in current.items() if i not in previous or not _same(previous[i], r)]
    gone = [i for i in previous if i not in current]
    return changed, gone


def build_feed(
    feed: str,
    observations: Iterable[Observation],
    network: Network,
    previous: Mapping[str, Record],
) -> tuple[dict[str, Record], Counter[str]]:
    """Records for every train in one feed, and a count of the trains left out and why."""
    records: dict[str, Record] = {}
    skipped: Counter[str] = Counter()
    for obs in observations:
        key = f"{feed}:{obs.trip_id}"
        record = build_record(feed, obs, network, previous.get(key))
        if record is None:
            skipped[f"unknown stop {obs.stop_id}"] += 1
        else:
            records[key] = record
    return records, skipped
