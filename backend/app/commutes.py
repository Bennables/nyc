"""Replays a commute against the predicted trains, to see whether it still gets there on time.

This module is pure: it has no clock, no Redis and no database. Everything is epoch seconds.

A commute is a list of legs, each a ride (a route from one station to another, in a direction) or
a walk. `evaluate` plays the legs in order from the time the user leaves: at each ride it takes
the first train that serves both stations and that the user can still catch, and the time that
train gets to the second station is the start of the next leg. How much time is left before the
arrive-by time, and how long the waits were, decide the verdict (design document 15.2).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, tzinfo
from datetime import time as clock_time
from typing import Literal

from .realtime import StopPrediction, TripPrediction

Status = Literal["ok", "late", "gap", "unknown"]


@dataclass(frozen=True, slots=True)
class Leg:
    kind: Literal["ride", "walk"]
    route_id: str | None = None
    from_station: str | None = None
    to_station: str | None = None
    direction: str | None = None  # "N" or "S": the letter at the end of the platform ids
    walk_s: int = 0


@dataclass(frozen=True, slots=True)
class CommuteSpec:
    legs: tuple[Leg, ...]
    leave_at: int  # when the user leaves their door
    arrive_by: int
    start_walk_s: int = 0  # from the door to the first station
    end_walk_s: int = 0  # from the last station to the destination
    margin_s: int = 600  # the user wants to arrive at least this long before arrive_by
    gap_s: int = 600  # the longest wait for a train that the user accepts


@dataclass(frozen=True, slots=True)
class LegResult:
    leg: Leg
    start: int  # when the user is ready for this leg: at the station, for a ride
    board: int | None  # a ride: when the train leaves; a walk: None
    end: int
    wait_s: int  # a ride: board - start; a walk: 0
    trip_id: str | None


@dataclass(frozen=True, slots=True)
class Verdict:
    status: Status
    arrival: int | None  # None when unknown
    slack_s: int | None  # arrive_by - arrival, None when unknown
    legs: tuple[LegResult, ...]
    gap_leg: int | None  # index in spec.legs of the first ride that waited more than gap_s
    unknown_leg: int | None  # index in spec.legs of the first ride with no usable train


def local_epoch(day: date, hhmm: str, tz: tzinfo) -> int:
    """When `hhmm` is on the wall clock of `day` in `tz`, in epoch seconds."""
    return int(datetime.combine(day, clock_time.fromisoformat(hhmm), tzinfo=tz).timestamp())


def _time_at(stop: StopPrediction, *, first: Literal["departure", "arrival"]) -> int | None:
    if first == "departure":
        return stop.departure if stop.departure is not None else stop.arrival
    return stop.arrival if stop.arrival is not None else stop.departure


def _board(leg: Leg, ready: int, trips: Sequence[TripPrediction]) -> tuple[int, int, str] | None:
    """The train to take for a ride: (boarding time, time it gets there, trip id), or None."""
    start = f"{leg.from_station}{leg.direction}"
    end = f"{leg.to_station}{leg.direction}"
    best: tuple[int, int, str] | None = None
    for trip in trips:
        if trip.route_id != leg.route_id:
            continue
        ids = [s.stop_id for s in trip.stops]
        if start not in ids:
            continue
        i = ids.index(start)
        if end not in ids[i + 1 :]:
            continue
        j = ids.index(end, i + 1)
        boards = _time_at(trip.stops[i], first="departure")
        arrives = _time_at(trip.stops[j], first="arrival")
        if boards is None or arrives is None or boards < ready:
            continue
        if best is None or (boards, arrives) < best[:2]:
            best = (boards, arrives, trip.trip_id)
    return best


def evaluate(spec: CommuteSpec, trips: Sequence[TripPrediction]) -> Verdict:
    """How the commute would go if the user left at `spec.leave_at`."""
    now = spec.leave_at + spec.start_walk_s
    results: list[LegResult] = []
    gap_leg: int | None = None
    for i, leg in enumerate(spec.legs):
        if leg.kind == "walk":
            results.append(LegResult(leg, now, None, now + leg.walk_s, 0, None))
            now += leg.walk_s
            continue
        found = _board(leg, now, trips)
        if found is None:
            return Verdict("unknown", None, None, tuple(results), None, i)
        board, end, trip_id = found
        wait = board - now
        if gap_leg is None and wait > spec.gap_s:
            gap_leg = i
        results.append(LegResult(leg, now, board, end, wait, trip_id))
        now = end
    arrival = now + spec.end_walk_s
    slack = spec.arrive_by - arrival
    status: Status = "late" if slack < spec.margin_s else "gap" if gap_leg is not None else "ok"
    return Verdict(status, arrival, slack, tuple(results), gap_leg, None)


def suggest_leave_by(
    spec: CommuteSpec,
    trips: Sequence[TripPrediction],
    *,
    step_s: int = 60,
    max_back_s: int = 3600,
) -> int | None:
    """The latest time to leave, no more than `max_back_s` earlier than usual, that is not late.

    Tries the usual leave time and then earlier ones, `step_s` at a time. Returns None when no
    time works, or when there are not enough predicted trains to tell.
    """
    for back in range(0, max_back_s + 1, step_s):
        earlier = replace(spec, leave_at=spec.leave_at - back)
        if evaluate(earlier, trips).status not in ("late", "unknown"):
            return earlier.leave_at
    return None
