"""The commute verdict (docs/DESIGN.md sections 15.1, 15.2 and 15.5). Pure logic, no services.

Times are epoch seconds. `at(h, m, s)` gives the time of day on one fixed day, so a number in a
test reads like a clock time and the arithmetic in a comment can be checked by hand.
"""

from __future__ import annotations

import copy
import dataclasses
import itertools

import pytest

from app.commutes import CommuteSpec, Leg, LegResult, Verdict, evaluate, suggest_leave_by
from app.realtime import StopPrediction, TripPrediction

MIDNIGHT = 1_767_225_600  # an arbitrary fixed midnight (UTC); only the offsets matter


def at(h: int, m: int = 0, s: int = 0) -> int:
    return MIDNIGHT + h * 3600 + m * 60 + s


LEAVE = at(8)
ARRIVE_BY = at(9)

# ---- builders ---------------------------------------------------------------------------------


def ride(route="A", frm="A02", to="A09", direction="N") -> Leg:
    return Leg(kind="ride", route_id=route, from_station=frm, to_station=to, direction=direction)


def walk(seconds: int) -> Leg:
    return Leg(kind="walk", walk_s=seconds)


RIDE = ride()  # the A, uptown, from A02 to A09


def stops_of(*stops) -> tuple[StopPrediction, ...]:
    """(stop_id, arrival, departure) tuples to StopPrediction objects."""
    return tuple(StopPrediction(stop_id=s, arrival=a, departure=d) for s, a, d in stops)


def raw_trip(trip_id: str, *stops, route: str = "A") -> TripPrediction:
    return TripPrediction(trip_id=trip_id, route_id=route, stops=stops_of(*stops))


def trip(
    trip_id: str,
    board: int,
    end: int,
    *,
    route: str = "A",
    frm: str = "A02N",
    to: str = "A09N",
    dwell_s: int = 30,
) -> TripPrediction:
    """A trip that stands at `frm` until `board` and reaches `to` at `end`.

    Both stops get an arrival and a departure (`dwell_s` apart), so a rule that must use the
    departure at the first platform, or the arrival at the second, shows up in every test.
    """
    return raw_trip(
        trip_id,
        (frm, board - dwell_s, board),
        (to, end, end + dwell_s),
        route=route,
    )


def commute(*legs: Leg, leave_at: int = LEAVE, arrive_by: int = ARRIVE_BY, **kw) -> CommuteSpec:
    return CommuteSpec(legs=tuple(legs), leave_at=leave_at, arrive_by=arrive_by, **kw)


def one_ride(**kw) -> CommuteSpec:
    return commute(RIDE, **kw)


def details(result: LegResult) -> tuple:
    """(start, board, end, wait_s, trip_id) of a leg result."""
    return (result.start, result.board, result.end, result.wait_s, result.trip_id)


# ---- a ride served on time --------------------------------------------------------------------


def test_one_ride_served_on_time():
    # Leave 8:00, the train boards at 8:03 (3 min wait) and reaches A09 at 8:20.
    # Arrival 8:20, arrive-by 9:00: 40 min to spare, far more than the 10 min margin.
    v = evaluate(one_ride(), [trip("T1", at(8, 3), at(8, 20))])
    assert v.status == "ok"
    assert v.arrival == at(8, 20)
    assert v.slack_s == 2400
    assert v.gap_leg is None
    assert v.unknown_leg is None
    (r,) = v.legs
    assert r.leg == RIDE
    assert details(r) == (at(8), at(8, 3), at(8, 20), 180, "T1")


def test_defaults_of_the_dataclasses():
    leg = Leg(kind="walk")
    assert (leg.route_id, leg.from_station, leg.to_station, leg.direction) == (None,) * 4
    assert leg.walk_s == 0
    spec = CommuteSpec(legs=(RIDE,), leave_at=LEAVE, arrive_by=ARRIVE_BY)
    assert (spec.start_walk_s, spec.end_walk_s) == (0, 0)
    assert (spec.margin_s, spec.gap_s) == (600, 600)


def test_the_returned_objects_are_the_documented_types():
    v = evaluate(one_ride(), [trip("T1", at(8, 3), at(8, 20))])
    assert isinstance(v, Verdict)
    assert isinstance(v.legs[0], LegResult)


# ---- status: the margin -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slack", "status"),
    [
        (1800, "ok"),
        (601, "ok"),
        (600, "ok"),  # exactly the margin: not late
        (599, "late"),  # one second short
        (1, "late"),
        (0, "late"),  # arriving exactly at arrive-by leaves no margin
        (-1, "late"),  # one second after arrive-by
        (-3600, "late"),
    ],
)
def test_status_around_the_default_margin(slack, status):
    # The train boards at 8:00 sharp (no wait) and ends so that arrive_by - arrival == slack.
    end = ARRIVE_BY - slack
    v = evaluate(one_ride(), [trip("T1", at(8), end)])
    assert v.status == status
    assert v.arrival == end
    assert v.slack_s == slack


@pytest.mark.parametrize(
    ("margin_s", "slack", "status"),
    [
        (0, 0, "ok"),
        (0, -1, "late"),
        (300, 300, "ok"),
        (300, 299, "late"),
        (1800, 1800, "ok"),
        (1800, 1799, "late"),
    ],
)
def test_status_around_a_custom_margin(margin_s, slack, status):
    v = evaluate(one_ride(margin_s=margin_s), [trip("T1", at(8), ARRIVE_BY - slack)])
    assert v.status == status
    assert v.slack_s == slack


def test_arriving_after_arrive_by_has_negative_slack():
    # Arrives 9:07:30, 7.5 min after arrive-by.
    v = evaluate(one_ride(), [trip("T1", at(8, 30), at(9, 7, 30))])
    assert v.status == "late"
    assert v.arrival == at(9, 7, 30)
    assert v.slack_s == -450


# ---- status: the gap --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("wait_s", "status", "gap_leg"),
    [
        (0, "ok", None),
        (599, "ok", None),
        (600, "ok", None),  # a wait equal to gap_s is fine
        (601, "gap", 0),  # one second more is a gap
        (1200, "gap", 0),
    ],
)
def test_status_around_the_default_gap(wait_s, status, gap_leg):
    # Plenty of slack: the train ends 10 min after boarding, which is before 8:30 at the latest.
    board = LEAVE + wait_s
    v = evaluate(one_ride(), [trip("T1", board, board + 600)])
    assert v.status == status
    assert v.gap_leg == gap_leg
    assert v.legs[0].wait_s == wait_s
    assert v.slack_s == ARRIVE_BY - (board + 600)  # reported whatever the status


@pytest.mark.parametrize(
    ("gap_s", "wait_s", "status"),
    [
        (0, 0, "ok"),
        (0, 1, "gap"),
        (120, 120, "ok"),
        (120, 121, "gap"),
        (1800, 1200, "ok"),
    ],
)
def test_status_around_a_custom_gap(gap_s, wait_s, status):
    board = LEAVE + wait_s
    v = evaluate(one_ride(gap_s=gap_s), [trip("T1", board, board + 600)])
    assert v.status == status


def test_a_gap_with_a_healthy_arrival_is_status_gap():
    # Leave 8:00, board 8:12 (12 min wait > 10), end 8:30: 30 min to spare.
    v = evaluate(one_ride(), [trip("T1", at(8, 12), at(8, 30))])
    assert v.status == "gap"
    assert v.arrival == at(8, 30)
    assert v.slack_s == 1800
    assert v.gap_leg == 0
    assert v.unknown_leg is None


def test_late_wins_over_gap_and_the_gap_leg_is_still_reported():
    # Leave 8:00, board 8:12 (gap), end 8:55: only 5 min to spare (< 10), so late.
    v = evaluate(one_ride(), [trip("T1", at(8, 12), at(8, 55))])
    assert v.status == "late"
    assert v.slack_s == 300
    assert v.gap_leg == 0


def test_gap_leg_is_set_when_the_arrival_is_after_arrive_by_too():
    v = evaluate(one_ride(), [trip("T1", at(8, 12), at(9, 10))])
    assert v.status == "late"
    assert v.slack_s == -600
    assert v.gap_leg == 0


def test_a_late_commute_without_a_gap_has_no_gap_leg():
    v = evaluate(one_ride(), [trip("T1", at(8, 5), at(9, 5))])
    assert v.status == "late"
    assert v.gap_leg is None


def test_gap_leg_counts_walk_legs_in_the_index():
    # Legs: 0 walk, 1 ride. The wait at the ride (index 1) is the gap.
    # Walk 2 min: t = 8:02. Board 8:14 (12 min wait), end 8:30.
    spec = commute(walk(120), RIDE)
    v = evaluate(spec, [trip("T1", at(8, 14), at(8, 30))])
    assert v.status == "gap"
    assert v.gap_leg == 1


def test_gap_leg_is_the_first_ride_over_the_gap():
    # Legs: 0 ride (waits 11 min), 1 walk, 2 ride (waits 20 min). Both over 10 min: index 0.
    first, second = ride("A", "A02", "A09"), ride("C", "C01", "C05")
    spec = commute(first, walk(60), second)
    trips = [
        trip("A1", at(8, 11), at(8, 20)),  # t = 8:00, wait 660
        trip("C1", at(8, 41), at(8, 50), route="C", frm="C01N", to="C05N"),  # t = 8:21, wait 1200
    ]
    v = evaluate(spec, trips)
    assert v.gap_leg == 0
    assert [r.wait_s for r in v.legs] == [660, 0, 1200]  # the C: 8:41 - 8:21 = 20 min


def test_gap_leg_skips_a_ride_with_a_short_wait():
    # Ride 0 waits 5 min, walk, ride 2 waits 15 min: only index 2 is a gap.
    first, second = ride("A", "A02", "A09"), ride("C", "C01", "C05")
    spec = commute(first, walk(60), second)
    trips = [
        trip("A1", at(8, 5), at(8, 20)),  # t = 8:00, wait 300
        trip("C1", at(8, 36), at(8, 50), route="C", frm="C01N", to="C05N"),  # t = 8:21, wait 900
    ]
    v = evaluate(spec, trips)
    assert v.status == "gap"
    assert v.gap_leg == 2


def test_a_wait_on_a_later_ride_is_measured_from_when_the_user_gets_there():
    # Ride ends 8:20, walk 5 min, so the user is at the next platform at 8:25.
    # The next train boards at 8:35: wait 10 min exactly, which is fine.
    first, second = ride("A", "A02", "A09"), ride("C", "C01", "C05")
    spec = commute(first, walk(300), second)
    trips = [
        trip("A1", at(8, 1), at(8, 20)),
        trip("C1", at(8, 35), at(8, 50), route="C", frm="C01N", to="C05N"),
    ]
    v = evaluate(spec, trips)
    assert v.legs[2].wait_s == 600
    assert v.status == "ok"
    assert v.gap_leg is None


# ---- which train is taken ---------------------------------------------------------------------


def test_a_train_boarding_exactly_when_the_user_is_there_is_catchable():
    v = evaluate(one_ride(), [trip("T1", LEAVE, at(8, 20))])
    assert details(v.legs[0]) == (LEAVE, LEAVE, at(8, 20), 0, "T1")


def test_a_train_one_second_before_the_user_is_missed():
    # T1 leaves at 7:59:59, one second before the user is on the platform; the next one is taken.
    v = evaluate(one_ride(), [trip("T1", LEAVE - 1, at(8, 20)), trip("T2", at(8, 5), at(8, 25))])
    assert v.legs[0].trip_id == "T2"
    assert v.legs[0].wait_s == 300


def test_missing_the_only_train_by_one_second_is_unknown():
    v = evaluate(one_ride(), [trip("T1", LEAVE - 1, at(8, 20))])
    assert v.status == "unknown"
    assert v.unknown_leg == 0


def test_the_earliest_boarding_is_taken_whatever_the_order_of_the_trips():
    trips = [
        trip("T3", at(8, 20), at(8, 40)),
        trip("T1", at(8, 5), at(8, 25)),
        trip("T2", at(8, 10), at(8, 30)),
    ]
    v = evaluate(one_ride(), trips)
    assert v.legs[0].trip_id == "T1"
    assert v.arrival == at(8, 25)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_equal_boarding_times_are_broken_by_the_earliest_end(order):
    trips = [trip("slow", at(8, 5), at(8, 30)), trip("fast", at(8, 5), at(8, 22))]
    v = evaluate(one_ride(), [trips[i] for i in order])
    assert v.legs[0].trip_id == "fast"
    assert v.legs[0].end == at(8, 22)


def test_the_earliest_boarding_wins_even_when_a_later_train_would_arrive_sooner():
    # Spec 15.5 as written: earliest boarding first, end time only breaks ties.
    # The local boards 8:05 and ends 8:40; the express boards 8:10 and ends 8:25. Local is taken.
    local = trip("local", at(8, 5), at(8, 40))
    express = trip("express", at(8, 10), at(8, 25))
    v = evaluate(one_ride(), [express, local])
    assert v.legs[0].trip_id == "local"
    assert v.arrival == at(8, 40)


def test_a_trip_with_the_platforms_in_the_wrong_order_is_not_usable():
    backwards = raw_trip("back", ("A09N", at(8, 3), at(8, 4)), ("A02N", at(8, 10), at(8, 11)))
    v = evaluate(one_ride(), [backwards])
    assert v.status == "unknown"
    assert v.unknown_leg == 0


def test_a_backwards_trip_is_skipped_for_a_usable_later_one():
    backwards = raw_trip("back", ("A09N", at(8, 3), at(8, 4)), ("A02N", at(8, 10), at(8, 11)))
    good = trip("good", at(8, 15), at(8, 35))
    v = evaluate(one_ride(), [backwards, good])
    assert v.legs[0].trip_id == "good"


def test_a_trip_of_another_route_is_not_used():
    # An earlier C train calls at the same platforms; the A leg must not use it.
    other = trip("C1", at(8, 2), at(8, 15), route="C")
    ours = trip("A1", at(8, 6), at(8, 20), route="A")
    v = evaluate(one_ride(), [other, ours])
    assert v.legs[0].trip_id == "A1"
    assert evaluate(one_ride(), [other]).status == "unknown"


@pytest.mark.parametrize(
    "stops",
    [
        [("A02N", at(8, 2), at(8, 3))],  # never reaches the second platform
        [("A09N", at(8, 15), at(8, 16))],  # never calls at the first platform
        [("A05N", at(8, 3), at(8, 4)), ("A07N", at(8, 9), at(8, 10))],  # neither
    ],
    ids=["no-second-platform", "no-first-platform", "neither"],
)
def test_a_trip_missing_a_platform_is_not_used(stops):
    partial = raw_trip("partial", *stops)
    assert evaluate(one_ride(), [partial]).status == "unknown"
    good = trip("good", at(8, 30), at(8, 50))
    v = evaluate(one_ride(), [partial, good])
    assert v.legs[0].trip_id == "good"


def test_the_wrong_direction_letter_is_not_used():
    # Downtown platforms for an uptown leg, even though the station ids are the right ones.
    south = trip("south", at(8, 2), at(8, 15), frm="A02S", to="A09S")
    north = trip("north", at(8, 10), at(8, 25))
    v = evaluate(one_ride(), [south, north])
    assert v.legs[0].trip_id == "north"
    assert evaluate(one_ride(), [south]).status == "unknown"


def test_a_downtown_leg_uses_the_south_platforms():
    leg = ride(frm="A09", to="A02", direction="S")
    south = trip("south", at(8, 2), at(8, 15), frm="A09S", to="A02S")
    north = trip("north", at(8, 1), at(8, 14), frm="A09N", to="A02N")
    v = evaluate(commute(leg), [north, south])
    assert v.legs[0].trip_id == "south"


def test_a_platform_of_another_station_with_the_same_direction_is_not_the_stop():
    # Only the exact platform id counts: "A02N" is not "A020N" or "XA02N".
    near = raw_trip("near", ("A020N", at(8, 3), at(8, 4)), ("A09N", at(8, 15), at(8, 16)))
    assert evaluate(one_ride(), [near]).status == "unknown"


def test_a_trip_that_calls_at_other_stops_in_between_is_used():
    t = raw_trip(
        "T1",
        ("A01N", at(7, 58), at(7, 59)),  # before the first platform
        ("A02N", at(8, 3), at(8, 4)),
        ("A05N", at(8, 8), at(8, 9)),
        ("A07N", at(8, 12), at(8, 13)),
        ("A09N", at(8, 16), at(8, 17)),
        ("A10N", at(8, 20), at(8, 21)),  # after the second
    )
    v = evaluate(one_ride(), [t])
    assert details(v.legs[0]) == (LEAVE, at(8, 4), at(8, 16), 240, "T1")


def test_boarding_uses_the_departure_when_there_is_one():
    # The train is in the station from 8:04:50 to 8:05:20. The user is there at 8:05:00,
    # so the train is still catchable and the boarding is the departure.
    t = raw_trip("T1", ("A02N", at(8, 4, 50), at(8, 5, 20)), ("A09N", at(8, 20), None))
    v = evaluate(one_ride(leave_at=at(8, 5)), [t])
    assert details(v.legs[0]) == (at(8, 5), at(8, 5, 20), at(8, 20), 20, "T1")


def test_a_train_is_gone_once_its_departure_has_passed():
    # Arrives 8:04:50, departs 8:05:20. The user gets there at 8:05:21: gone.
    t = raw_trip("T1", ("A02N", at(8, 4, 50), at(8, 5, 20)), ("A09N", at(8, 20), None))
    v = evaluate(one_ride(leave_at=at(8, 5, 21)), [t])
    assert v.status == "unknown"


def test_boarding_falls_back_to_the_arrival_without_a_departure():
    t = raw_trip("T1", ("A02N", at(8, 5), None), ("A09N", at(8, 20), at(8, 21)))
    v = evaluate(one_ride(), [t])
    assert v.legs[0].board == at(8, 5)
    assert v.legs[0].wait_s == 300


def test_the_end_uses_the_arrival_when_there_is_one():
    t = raw_trip("T1", ("A02N", at(8, 4), at(8, 5)), ("A09N", at(8, 20), at(8, 21)))
    v = evaluate(one_ride(), [t])
    assert v.legs[0].end == at(8, 20)
    assert v.arrival == at(8, 20)


def test_the_end_falls_back_to_the_departure_without_an_arrival():
    t = raw_trip("T1", ("A02N", at(8, 4), at(8, 5)), ("A09N", None, at(8, 21)))
    v = evaluate(one_ride(), [t])
    assert v.legs[0].end == at(8, 21)
    assert v.arrival == at(8, 21)


def test_a_first_stop_with_neither_time_is_not_usable():
    t = raw_trip("T1", ("A02N", None, None), ("A09N", at(8, 20), at(8, 21)))
    v = evaluate(one_ride(), [t])
    assert v.status == "unknown"
    assert v.unknown_leg == 0


def test_a_last_stop_with_neither_time_is_not_usable():
    t = raw_trip("T1", ("A02N", at(8, 4), at(8, 5)), ("A09N", None, None))
    assert evaluate(one_ride(), [t]).status == "unknown"


def test_a_trip_with_a_timeless_stop_is_skipped_for_a_usable_later_one():
    dead = raw_trip("dead", ("A02N", None, None), ("A09N", at(8, 10), None))
    good = trip("good", at(8, 20), at(8, 40))
    v = evaluate(one_ride(), [dead, good])
    assert v.legs[0].trip_id == "good"


def test_a_timeless_stop_elsewhere_in_the_trip_does_not_matter():
    t = raw_trip(
        "T1",
        ("A02N", at(8, 4), at(8, 5)),
        ("A05N", None, None),  # the feed has nothing for this one
        ("A09N", at(8, 20), at(8, 21)),
    )
    v = evaluate(one_ride(), [t])
    assert v.legs[0].trip_id == "T1"


def test_trips_can_be_given_as_a_tuple_or_a_list():
    trips = [trip("T1", at(8, 5), at(8, 20))]
    assert evaluate(one_ride(), tuple(trips)) == evaluate(one_ride(), trips)


# ---- walks and several legs -------------------------------------------------------------------


def test_start_walk_shifts_the_first_start():
    # Leave 8:00, walk 5 min to the station: on the platform at 8:05.
    # A train at 8:04 is missed, the one at 8:08 is taken.
    spec = one_ride(start_walk_s=300)
    v = evaluate(spec, [trip("early", at(8, 4), at(8, 18)), trip("T1", at(8, 8), at(8, 22))])
    assert details(v.legs[0]) == (at(8, 5), at(8, 8), at(8, 22), 180, "T1")


def test_a_train_boarding_exactly_after_the_start_walk_is_catchable():
    spec = one_ride(start_walk_s=300)
    v = evaluate(spec, [trip("T1", at(8, 5), at(8, 22))])
    assert v.legs[0].wait_s == 0


def test_end_walk_is_added_to_the_arrival():
    # The train ends at 8:20. A 4 min walk gets the user to the destination at 8:24.
    v = evaluate(one_ride(end_walk_s=240), [trip("T1", at(8, 5), at(8, 20))])
    assert v.arrival == at(8, 24)
    assert v.slack_s == ARRIVE_BY - at(8, 24)
    assert v.legs[0].end == at(8, 20)  # the leg itself ends at the platform


def test_end_walk_can_make_a_commute_late():
    # Ride ends 8:49, walk 2 min: 8:51, 9 min to spare, below the 10 min margin.
    v = evaluate(one_ride(end_walk_s=120), [trip("T1", at(8, 5), at(8, 49))])
    assert v.slack_s == 540
    assert v.status == "late"


def test_walk_legs_have_no_board_no_wait_and_no_trip():
    spec = commute(walk(240), RIDE, walk(90))
    v = evaluate(spec, [trip("T1", at(8, 7), at(8, 20))])
    first, ride_result, last = v.legs
    assert first.leg == walk(240)
    assert details(first) == (at(8), None, at(8, 4), 0, None)  # 8:00 + 4 min
    assert details(ride_result) == (at(8, 4), at(8, 7), at(8, 20), 180, "T1")
    assert last.leg == walk(90)
    assert details(last) == (at(8, 20), None, at(8, 21, 30), 0, None)
    assert v.arrival == at(8, 21, 30)


def test_a_walk_leg_at_the_end_and_an_end_walk_add_up():
    # Ride ends 8:20, walk leg 1 min, end walk 2 min: arrival 8:23.
    spec = commute(RIDE, walk(60), end_walk_s=120)
    v = evaluate(spec, [trip("T1", at(8, 5), at(8, 20))])
    assert v.arrival == at(8, 23)


def test_start_walk_and_a_leading_walk_leg_add_up():
    # 8:00 + 2 min (start walk) + 3 min (walk leg) = 8:05 at the platform.
    spec = commute(walk(180), RIDE, start_walk_s=120)
    v = evaluate(spec, [trip("T1", at(8, 5), at(8, 20))])
    assert v.legs[0].start == at(8, 2)
    assert v.legs[0].end == at(8, 5)
    assert v.legs[1].start == at(8, 5)
    assert v.legs[1].wait_s == 0


def test_each_legs_end_is_the_next_legs_start():
    spec = commute(ride("A", "A02", "A09"), walk(120), ride("C", "C01", "C05"), start_walk_s=60)
    trips = [
        trip("A1", at(8, 5), at(8, 15)),
        trip("C1", at(8, 20), at(8, 30), route="C", frm="C01N", to="C05N"),
    ]
    v = evaluate(spec, trips)
    assert v.legs[0].start == at(8, 1)
    for before, after in itertools.pairwise(v.legs):
        assert before.end == after.start


def _transfer_spec() -> CommuteSpec:
    """A to A12, a 3 min walk, then the C downtown from D12 to D20, then a 3 min walk out."""
    return commute(
        ride("A", "A02", "A12", "N"),
        walk(180),
        ride("C", "D12", "D20", "S"),
        start_walk_s=300,
        end_walk_s=180,
    )


A_TRAIN = trip("A1", at(8, 7), at(8, 19), frm="A02N", to="A12N")


def c_train(trip_id: str, board: int, end: int) -> TripPrediction:
    return trip(trip_id, board, end, route="C", frm="D12S", to="D20S")


def test_a_missed_connection_takes_the_next_train_and_arrives_later():
    # Door 8:00, platform 8:05, A boards 8:07 (wait 2 min), ends A12 8:19, walk 3 min: at the C
    # platform 8:22. The 8:20 C is gone; the 8:26 C is taken (wait 4 min) and ends 8:46.
    # End walk 3 min: arrival 8:49, slack 9:00 - 8:49 = 11 min = 660 s, over the margin: ok.
    c_missed = c_train("C1", at(8, 20), at(8, 40))
    c_next = c_train("C2", at(8, 26), at(8, 46))
    v = evaluate(_transfer_spec(), [A_TRAIN, c_missed, c_next])
    assert v.status == "ok"
    assert [r.leg for r in v.legs] == [
        ride("A", "A02", "A12", "N"),
        walk(180),
        ride("C", "D12", "D20", "S"),
    ]
    assert details(v.legs[0]) == (at(8, 5), at(8, 7), at(8, 19), 120, "A1")
    assert details(v.legs[1]) == (at(8, 19), None, at(8, 22), 0, None)
    assert details(v.legs[2]) == (at(8, 22), at(8, 26), at(8, 46), 240, "C2")
    assert v.arrival == at(8, 49)
    assert v.slack_s == 660


def test_a_made_connection_takes_the_train_and_arrives_sooner():
    # Same trip, but a C boards at exactly 8:22, as the user reaches the platform. It ends 8:42.
    # Arrival 8:42 + 3 min = 8:45, slack 15 min = 900 s.
    c_made = c_train("C1", at(8, 22), at(8, 42))
    c_next = c_train("C2", at(8, 26), at(8, 46))
    v = evaluate(_transfer_spec(), [A_TRAIN, c_next, c_made])
    assert details(v.legs[2]) == (at(8, 22), at(8, 22), at(8, 42), 0, "C1")
    assert v.arrival == at(8, 45)
    assert v.slack_s == 900


def test_a_connection_missed_by_one_second_costs_the_next_train():
    c_missed = c_train("C1", at(8, 22) - 1, at(8, 42))
    c_next = c_train("C2", at(8, 26), at(8, 46))
    v = evaluate(_transfer_spec(), [A_TRAIN, c_missed, c_next])
    assert v.legs[2].trip_id == "C2"


def test_a_missed_connection_can_turn_a_fine_commute_late():
    # With the made connection the slack is 900 s. If the next C is at 8:31 and ends 8:52,
    # arrival 8:55, slack 5 min = 300 s: late.
    c_next = c_train("C2", at(8, 31), at(8, 52))
    v = evaluate(_transfer_spec(), [A_TRAIN, c_next])
    assert v.arrival == at(8, 55)
    assert v.slack_s == 300
    assert v.status == "late"
    assert v.gap_leg is None  # the wait at the C is 9 min


def test_each_ride_only_uses_trips_of_its_own_route():
    # The first ride is the A and the second the C. A C train that happens to call at the first
    # leg's platforms, and an A train at the second leg's, must not be used.
    decoy_c = trip("decoyC", at(8, 6), at(8, 18), route="C", frm="A02N", to="A12N")
    decoy_a = trip("decoyA", at(8, 22), at(8, 40), route="A", frm="D12S", to="D20S")
    v = evaluate(_transfer_spec(), [decoy_c, decoy_a, A_TRAIN, c_train("C2", at(8, 26), at(8, 46))])
    assert [r.trip_id for r in v.legs] == ["A1", None, "C2"]


# ---- unknown ----------------------------------------------------------------------------------


def test_no_trip_for_the_first_ride_is_unknown():
    v = evaluate(one_ride(), [trip("other", at(8, 5), at(8, 20), route="C")])
    assert v.status == "unknown"
    assert v.unknown_leg == 0
    assert v.arrival is None
    assert v.slack_s is None
    assert v.gap_leg is None
    assert list(v.legs) == []


def test_no_trips_at_all_is_unknown():
    v = evaluate(one_ride(), [])
    assert (v.status, v.unknown_leg, v.arrival, v.slack_s, v.gap_leg) == (
        "unknown",
        0,
        None,
        None,
        None,
    )
    assert list(v.legs) == []


def test_no_trip_for_a_later_ride_keeps_the_legs_so_far():
    # Legs: 0 walk, 1 ride (served), 2 walk, 3 ride (no C train at all).
    first, second = ride("A", "A02", "A09"), ride("C", "C01", "C05")
    spec = commute(walk(60), first, walk(120), second)
    v = evaluate(spec, [trip("A1", at(8, 5), at(8, 20))])
    assert v.status == "unknown"
    assert v.unknown_leg == 3
    assert v.arrival is None
    assert v.slack_s is None
    assert v.gap_leg is None
    assert [r.leg for r in v.legs] == [walk(60), first, walk(120)]
    assert details(v.legs[1]) == (at(8, 1), at(8, 5), at(8, 20), 240, "A1")
    assert details(v.legs[2]) == (at(8, 20), None, at(8, 22), 0, None)


def test_a_later_ride_with_only_gone_trains_is_unknown():
    # The user reaches the C platform at 8:22; the only C left at 8:21:59.
    first, second = ride("A", "A02", "A09"), ride("C", "C01", "C05")
    spec = commute(first, walk(120), second)
    trips = [
        trip("A1", at(8, 5), at(8, 20)),
        trip("C1", at(8, 21, 59), at(8, 30), route="C", frm="C01N", to="C05N"),
    ]
    v = evaluate(spec, trips)
    assert v.status == "unknown"
    assert v.unknown_leg == 2
    assert len(v.legs) == 2


def test_predictions_that_only_cover_part_of_the_way_are_unknown():
    # The feed has the A train at A02 but its list stops before A09.
    short = raw_trip("T1", ("A02N", at(8, 4), at(8, 5)), ("A05N", at(8, 10), at(8, 11)))
    v = evaluate(one_ride(), [short])
    assert v.status == "unknown"
    assert v.unknown_leg == 0


def test_unknown_reports_no_gap_leg_even_after_a_long_wait():
    # The first ride waits 15 min (over the gap), then the second ride has no train.
    first, second = ride("A", "A02", "A09"), ride("C", "C01", "C05")
    spec = commute(first, second)
    v = evaluate(spec, [trip("A1", at(8, 15), at(8, 30))])
    assert v.status == "unknown"
    assert v.unknown_leg == 1
    assert v.gap_leg is None
    assert len(v.legs) == 1


def test_a_verdict_that_is_not_unknown_has_no_unknown_leg():
    v = evaluate(one_ride(), [trip("T1", at(8, 5), at(8, 20))])
    assert v.unknown_leg is None


# ---- suggest_leave_by -------------------------------------------------------------------------

# One A line, a train every 10 minutes from 8:00 to 8:50, each taking 20 minutes on board.
# Arrive-by 9:00 and a 10 min margin mean the train must end by 8:50, so it must board by 8:30.
EVERY_TEN = [trip(f"T{m}", at(8, m), at(8, m + 20)) for m in range(0, 60, 10)]


def at_leave(leave_at: int, **kw) -> CommuteSpec:
    return one_ride(leave_at=leave_at, **kw)


def test_suggest_returns_leave_at_itself_when_already_fine():
    # Leave 8:25: the 8:30 train ends 8:50, slack exactly 10 min: ok.
    assert suggest_leave_by(at_leave(at(8, 25)), EVERY_TEN) == at(8, 25)


def test_suggest_returns_leave_at_when_the_verdict_is_a_gap():
    # Leave 8:12: the 8:20 train ends 8:40. Wait 8 min, fine. Use a 5 min gap limit: a gap, but
    # only late and unknown are rejected, so leave_at itself is returned.
    spec = at_leave(at(8, 12), gap_s=300)
    assert evaluate(spec, EVERY_TEN).status == "gap"
    assert suggest_leave_by(spec, EVERY_TEN) == at(8, 12)


def test_suggest_goes_back_to_the_latest_minute_that_is_not_late():
    # Leave 8:35: the 8:40 train ends 9:00 (slack 0): late. Every minute back to 8:31 still
    # meets only the 8:40 train. At 8:30 the 8:30 train is catchable: ends 8:50, slack 10 min.
    spec = at_leave(at(8, 35))
    assert evaluate(spec, EVERY_TEN).status == "late"
    assert suggest_leave_by(spec, EVERY_TEN, step_s=60) == at(8, 30)


def test_suggest_with_the_default_step_is_one_minute():
    spec = at_leave(at(8, 35, 30))  # at 8:30:30 the 8:30 train is already gone
    # Tries 8:35:30, 8:34:30, ... 8:30:30 (late: the next train is the 8:40) and 8:29:30 (ok).
    assert suggest_leave_by(spec, EVERY_TEN) == at(8, 29, 30)


def test_suggest_respects_the_step():
    spec = at_leave(at(8, 35))
    # Every 7 minutes: 8:35 (late), 8:28 (the 8:30 train: ok).
    assert suggest_leave_by(spec, EVERY_TEN, step_s=420) == at(8, 28)
    # Every 5 minutes: 8:35 (late), 8:30 (ok).
    assert suggest_leave_by(spec, EVERY_TEN, step_s=300) == at(8, 30)
    # Every 20 minutes: 8:35 (late), 8:15 (the 8:20 train, ends 8:40: ok).
    assert suggest_leave_by(spec, EVERY_TEN, step_s=1200) == at(8, 15)


def test_suggest_tries_the_endpoint_leave_at_minus_max_back():
    spec = at_leave(at(8, 35))
    # 8:30 is exactly 300 s back: with 60 s steps it is the last one tried.
    assert suggest_leave_by(spec, EVERY_TEN, step_s=60, max_back_s=300) == at(8, 30)
    # One second less and 8:30 is out of reach.
    assert suggest_leave_by(spec, EVERY_TEN, step_s=60, max_back_s=299) is None


def test_suggest_endpoint_with_a_larger_step():
    spec = at_leave(at(8, 35))
    # 7 min steps: 8:35, 8:28. The endpoint 8:28 is 420 s back.
    assert suggest_leave_by(spec, EVERY_TEN, step_s=420, max_back_s=420) == at(8, 28)
    assert suggest_leave_by(spec, EVERY_TEN, step_s=420, max_back_s=419) is None


def test_suggest_does_not_go_back_further_than_max_back():
    spec = at_leave(at(8, 35))
    # A step of 5 min and a limit of 4 min 59 s tries only 8:35. A step of 5 min and 10 min tries
    # 8:35, 8:30, 8:25: 8:30 is fine. Nothing past the limit is ever returned.
    assert suggest_leave_by(spec, EVERY_TEN, step_s=300, max_back_s=299) is None
    assert suggest_leave_by(spec, EVERY_TEN, step_s=300, max_back_s=600) == at(8, 30)


def test_suggest_with_a_zero_max_back_only_tries_leave_at():
    late = at_leave(at(8, 35))
    assert suggest_leave_by(late, EVERY_TEN, max_back_s=0) is None
    fine = at_leave(at(8, 25))
    assert suggest_leave_by(fine, EVERY_TEN, max_back_s=0) == at(8, 25)


def test_suggest_is_none_when_it_is_late_at_every_step():
    # Only the 8:40 train exists (ends 9:00): any departure up to 8:40 is late.
    only_late = [trip("T40", at(8, 40), at(9, 0))]
    spec = at_leave(at(8, 35))
    assert evaluate(spec, only_late).status == "late"
    assert suggest_leave_by(spec, only_late, step_s=60, max_back_s=1800) is None


def test_suggest_is_none_when_unknown_at_every_step():
    assert suggest_leave_by(at_leave(at(8, 35)), []) is None
    gone = [trip("T1", at(7, 0), at(7, 20))]  # leaves before every time tried
    assert suggest_leave_by(at_leave(at(9, 0)), gone, step_s=60, max_back_s=3600) is None


def test_suggest_skips_unknown_steps_and_returns_the_first_known_one_that_is_not_late():
    # Only a 8:00 train (ends 8:20). Leaving 9:00 is unknown (gone). The first step where the
    # train is catchable is 8:00 sharp, 3600 s back: the default limit, endpoint included.
    only = [trip("T1", at(8, 0), at(8, 20))]
    spec = at_leave(at(9, 0), arrive_by=at(10, 0))
    assert evaluate(spec, only).status == "unknown"
    assert suggest_leave_by(spec, only) == at(8, 0)


def test_suggest_default_max_back_is_an_hour_endpoint_included():
    early = trip("T1", at(8, 0), at(8, 20))
    late_one = trip("T2", at(9, 35), at(9, 55))  # ends 5 min before arrive-by: late
    spec = at_leave(at(9, 0), arrive_by=at(10, 0))
    assert evaluate(spec, [early, late_one]).status == "late"
    # 9:00 back to 8:00 is 3600 s: the 8:00 train is caught at the endpoint.
    assert suggest_leave_by(spec, [early, late_one]) == at(8, 0)
    # The same train one second earlier is gone at 8:00 and 7:59 is out of reach.
    gone = trip("T1", at(8, 0) - 1, at(8, 20))
    assert suggest_leave_by(spec, [gone, late_one]) is None


def test_suggest_result_is_the_latest_step_that_works():
    # The property behind the function, checked over several leave times and steps.
    spec = at_leave(at(8, 51))
    for step_s in (60, 120, 300):
        found = suggest_leave_by(spec, EVERY_TEN, step_s=step_s, max_back_s=1800)
        assert found is not None
        assert evaluate(dataclasses.replace(spec, leave_at=found), EVERY_TEN).status not in (
            "late",
            "unknown",
        )
        for back in range(0, spec.leave_at - found, step_s):
            earlier = dataclasses.replace(spec, leave_at=spec.leave_at - back)
            assert evaluate(earlier, EVERY_TEN).status in ("late", "unknown")


def test_suggest_uses_the_specs_walks_and_margin():
    # Door to platform 5 min, margin 10 min, arrive-by 9:00: board by 8:30 still (ends 8:50).
    # Leaving at 8:30 means the platform at 8:35: late. Leaving 8:25 puts the user there at 8:30.
    spec = at_leave(at(8, 30), start_walk_s=300)
    assert suggest_leave_by(spec, EVERY_TEN, step_s=60) == at(8, 25)


# ---- hand-worked commutes ---------------------------------------------------------------------


def test_worked_example_a_simple_morning_ride():
    # Door 8:00. 5 min walk to A02. The A train leaves A02 at 8:07:00 (arrived 8:06:30), reaches
    # A09 at 8:21:30. 4 min walk to work.
    #   on the platform  8:00:00 + 300           = 8:05:00
    #   wait             8:07:00 - 8:05:00       = 120 s
    #   arrival          8:21:30 + 240           = 8:25:30
    #   slack            9:00:00 - 8:25:30       = 34:30 = 2070 s -> ok (>= 600)
    spec = one_ride(start_walk_s=300, end_walk_s=240)
    train = raw_trip("A-0807", ("A02N", at(8, 6, 30), at(8, 7)), ("A09N", at(8, 21, 30), at(8, 22)))
    v = evaluate(spec, [train])
    assert v == Verdict(
        status="ok",
        arrival=at(8, 25, 30),
        slack_s=2070,
        legs=v.legs,
        gap_leg=None,
        unknown_leg=None,
    )
    assert details(v.legs[0]) == (at(8, 5), at(8, 7), at(8, 21, 30), 120, "A-0807")


def test_worked_example_a_delayed_line_makes_the_commute_late():
    # Door 8:00, no walks. The next uptown A is delayed: it only leaves at 8:14 (wait 14 min,
    # over the 10 min gap) and reaches A09 at 8:56.
    #   arrival 8:56:00, slack 9:00:00 - 8:56:00 = 240 s < 600 -> late, with the gap at leg 0.
    v = evaluate(one_ride(), [trip("A-0814", at(8, 14), at(8, 56))])
    assert v.status == "late"
    assert v.arrival == at(8, 56)
    assert v.slack_s == 240
    assert v.gap_leg == 0


def test_worked_example_two_trains_with_a_walk_between_and_a_gap_at_the_second():
    # Door 8:10, arrive-by 9:15, margin 10 min, gap 10 min. No start walk.
    #   leg 0: A from A02 to A12. On the platform 8:10, train leaves 8:12, ends 8:30. Wait 120 s.
    #   leg 1: walk 4 min: 8:30 -> 8:34.
    #   leg 2: C from D12 to D20 (south). On the platform 8:34, train leaves 8:47: wait 13 min
    #          = 780 s > 600, a gap. It ends 9:01.
    #   end walk 3 min: arrival 9:04, slack 9:15 - 9:04 = 11 min = 660 s -> not late.
    #   status gap, gap_leg 2 (the index counts the walk).
    spec = commute(
        ride("A", "A02", "A12", "N"),
        walk(240),
        ride("C", "D12", "D20", "S"),
        leave_at=at(8, 10),
        arrive_by=at(9, 15),
        end_walk_s=180,
    )
    trips = [
        trip("A1", at(8, 12), at(8, 30), frm="A02N", to="A12N"),
        trip("C-early", at(8, 33), at(8, 50), route="C", frm="D12S", to="D20S"),  # missed by 1 min
        c_train("C-0847", at(8, 47), at(9, 1)),
        c_train("C-0857", at(8, 57), at(9, 11)),
    ]
    v = evaluate(spec, trips)
    assert v.status == "gap"
    assert v.gap_leg == 2
    assert [r.wait_s for r in v.legs] == [120, 0, 780]
    assert v.arrival == at(9, 4)
    assert v.slack_s == 660


def test_worked_example_leave_earlier_to_beat_a_late_commute():
    # Door 8:44, 6 min walk: on the platform at 8:50. Arrive-by 9:30, margin and gap 15 min.
    # Trains leave at 8:40 (gone), 8:55 and 9:05, and each ride takes 25 min.
    #   the 8:55 is taken: wait 5 min, ends 9:20, slack 10 min = 600 s < 900 -> late.
    # To catch the 8:40 the user must be on the platform by 8:40, so leave by 8:34 (8:34 + 6 min):
    #   ends 9:05, slack 25 min = 1500 s -> ok. Leaving 8:35 puts the user at 8:41: too late.
    trains = [
        trip("T0840", at(8, 40), at(9, 5)),
        trip("T0855", at(8, 55), at(9, 20)),
        trip("T0905", at(9, 5), at(9, 30)),
    ]
    spec = commute(
        RIDE,
        leave_at=at(8, 44),
        arrive_by=at(9, 30),
        start_walk_s=360,
        margin_s=900,
        gap_s=900,
    )
    v = evaluate(spec, trains)
    assert v.status == "late"
    assert v.slack_s == 600
    assert v.legs[0].trip_id == "T0855"
    assert suggest_leave_by(spec, trains, step_s=60, max_back_s=1800) == at(8, 34)
    # And at 8:34 the verdict is a clean ok on the 8:40 train: platform 8:40, ends 9:05.
    better = evaluate(dataclasses.replace(spec, leave_at=at(8, 34)), trains)
    assert (better.status, better.slack_s, better.legs[0].trip_id) == ("ok", 1500, "T0840")


# ---- purity -----------------------------------------------------------------------------------


def _mixed_world() -> tuple[CommuteSpec, list[TripPrediction]]:
    spec = commute(
        ride("A", "A02", "A12", "N"),
        walk(180),
        ride("C", "D12", "D20", "S"),
        start_walk_s=300,
        end_walk_s=180,
    )
    trips = [
        A_TRAIN,
        c_train("C1", at(8, 20), at(8, 40)),
        c_train("C2", at(8, 26), at(8, 46)),
        trip("other", at(8, 6), at(8, 18), route="B"),
    ]
    return spec, trips


def test_evaluate_does_not_change_its_inputs():
    spec, trips = _mixed_world()
    spec_before, trips_before = copy.deepcopy(spec), copy.deepcopy(trips)
    ordered = list(trips)
    evaluate(spec, trips)
    assert spec == spec_before
    assert trips == trips_before
    assert all(a is b for a, b in zip(trips, ordered, strict=True))  # not reordered or replaced


def test_suggest_leave_by_does_not_change_its_inputs():
    spec, trips = _mixed_world()
    spec_before, trips_before = copy.deepcopy(spec), copy.deepcopy(trips)
    suggest_leave_by(spec, trips)
    assert spec == spec_before
    assert trips == trips_before


def test_evaluate_is_deterministic():
    spec, trips = _mixed_world()
    assert evaluate(spec, trips) == evaluate(spec, trips)
    assert suggest_leave_by(spec, trips) == suggest_leave_by(spec, trips)


def test_the_order_of_the_trips_does_not_matter():
    spec, trips = _mixed_world()
    expected = evaluate(spec, trips)
    for permutation in itertools.permutations(trips):
        assert evaluate(spec, list(permutation)) == expected


@pytest.mark.parametrize(
    "instance",
    [
        Leg(kind="walk", walk_s=60),
        CommuteSpec(legs=(RIDE,), leave_at=LEAVE, arrive_by=ARRIVE_BY),
        LegResult(leg=RIDE, start=1, board=2, end=3, wait_s=1, trip_id="T1"),
        Verdict(
            status="unknown",
            arrival=None,
            slack_s=None,
            legs=(),
            gap_leg=None,
            unknown_leg=0,
        ),
    ],
    ids=["Leg", "CommuteSpec", "LegResult", "Verdict"],
)
def test_the_dataclasses_are_frozen(instance):
    assert dataclasses.is_dataclass(instance)
    field = dataclasses.fields(instance)[0].name
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(instance, field, "changed")


def test_verdicts_of_equal_inputs_are_equal():
    spec, trips = _mixed_world()
    assert evaluate(copy.deepcopy(spec), copy.deepcopy(trips)) == evaluate(spec, trips)
