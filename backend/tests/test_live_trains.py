"""Parsing a realtime feed and turning its trains into animatable records. No services needed."""

from __future__ import annotations

import pytest
from google.transit import gtfs_realtime_pb2 as pb

from app import realtime, trains
from app.realtime import IN_TRANSIT_TO, STOPPED_AT, Observation, StopTime
from app.segments import Polyline, path_between

# ---- building feeds ---------------------------------------------------------------------------


def feed_bytes(vehicles: list[dict] = (), trip_updates: list[dict] = ()) -> bytes:
    msg = pb.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = 1_000
    n = 0
    for tu in trip_updates:
        e = msg.entity.add()
        n += 1
        e.id = str(n)
        e.trip_update.trip.trip_id = tu["trip"]
        e.trip_update.trip.route_id = tu.get("route", "A")
        for stop, arrival, departure in tu["stops"]:
            u = e.trip_update.stop_time_update.add()
            u.stop_id = stop
            if arrival:
                u.arrival.time = arrival
            if departure:
                u.departure.time = departure
    for v in vehicles:
        e = msg.entity.add()
        n += 1
        e.id = str(n)
        e.vehicle.trip.trip_id = v["trip"]
        e.vehicle.trip.route_id = v.get("route", "A")
        e.vehicle.stop_id = v["stop"]
        e.vehicle.current_status = pb.VehiclePosition.VehicleStopStatus.Value(v["status"])
        e.vehicle.current_stop_sequence = v.get("seq", 1)
        e.vehicle.timestamp = v.get("ts", 990)
    return msg.SerializeToString()


def test_parse_joins_vehicle_with_its_trip_update():
    data = feed_bytes(
        vehicles=[{"trip": "t1", "stop": "A02S", "status": "IN_TRANSIT_TO", "seq": 7, "ts": 995}],
        trip_updates=[{"trip": "t1", "stops": [("A02S", 1_030, 1_050), ("A03S", 1_100, None)]}],
    )
    (obs,) = realtime.parse_feed(data)
    assert (obs.trip_id, obs.route_id, obs.stop_id) == ("t1", "A", "A02S")
    assert (obs.status, obs.stop_sequence, obs.timestamp) == (IN_TRANSIT_TO, 7, 995)
    assert obs.upcoming == (StopTime("A02S", 1_030, 1_050), StopTime("A03S", 1_100, None))


def test_a_trip_without_a_vehicle_is_not_on_the_map():
    data = feed_bytes(trip_updates=[{"trip": "t1", "stops": [("A02S", 1_030, None)]}])
    assert realtime.parse_feed(data) == []


def test_a_vehicle_without_a_trip_update_has_nothing_ahead():
    data = feed_bytes(vehicles=[{"trip": "t1", "stop": "A02S", "status": "STOPPED_AT"}])
    (obs,) = realtime.parse_feed(data)
    assert obs.upcoming == ()


def test_vehicles_missing_a_stop_or_time_are_ignored():
    data = feed_bytes(
        vehicles=[
            {"trip": "t1", "stop": "", "status": "STOPPED_AT"},
            {"trip": "t2", "stop": "A02S", "status": "STOPPED_AT", "ts": 0},
        ]
    )
    assert realtime.parse_feed(data) == []


def test_garbage_is_rejected():
    with pytest.raises(ValueError, match="not a GTFS-realtime feed"):
        realtime.parse_feed(b"<html>503 Service Unavailable</html>")


# ---- track between stations -------------------------------------------------------------------

# A line running east along latitude 40.70, with stations on or near it.
EAST = Polyline([(-74.00, 40.70), (-73.99, 40.70), (-73.98, 40.70), (-73.97, 40.70)])
A, B, C = (-74.00, 40.70), (-73.985, 40.7002), (-73.97, 40.70)


def test_path_runs_between_the_stations_along_the_line():
    path = path_between([EAST], A, C)
    assert path[0] == A and path[-1] == C
    assert [p[0] for p in path] == sorted(p[0] for p in path)  # west to east
    assert (-73.99, 40.7) in path and (-73.98, 40.7) in path  # follows the vertices


def test_path_in_the_other_direction_is_the_same_track_reversed():
    assert path_between([EAST], C, A) == list(reversed(path_between([EAST], A, C)))


def test_a_station_beside_the_line_still_starts_and_ends_the_path_exactly():
    path = path_between([EAST], A, B)
    assert path[0] == A and path[-1] == B
    assert (-73.98, 40.7) not in path  # that vertex is past B


def test_the_line_that_passes_both_stations_is_chosen():
    far = Polyline([(-74.00, 40.80), (-73.97, 40.80)])
    assert path_between([far, EAST], A, C) == path_between([EAST], A, C)


def test_with_no_line_near_both_stations_the_path_is_straight():
    far = Polyline([(-74.00, 40.80), (-73.97, 40.80)])
    assert path_between([far], A, C) == [A, C]
    assert path_between([], A, C) == [A, C]


def test_a_polyline_needs_two_points():
    with pytest.raises(ValueError):
        Polyline([(0.0, 0.0)])


# ---- observation to record --------------------------------------------------------------------

STATIONS = {
    "A01": (-74.00, 40.70),
    "A02": (-73.99, 40.70),
    "A03": (-73.98, 40.70),
    "A04": (-73.97, 40.70),
}


@pytest.fixture
def network() -> trains.Network:
    return trains.Network(STATIONS, {"A": [EAST]})


def obs(stop: str, status: str, *, ahead=(), seq=10, ts=1_000, trip="t1") -> Observation:
    return Observation(trip, "A", stop, status, seq, ts, tuple(ahead))


def test_platform_ids_resolve_to_their_station(network):
    assert network.station_of("A02N") == "A02"
    assert network.station_of("A02") == "A02"
    assert network.station_of("A09S") is None
    assert network.station_of("A02X") is None


def test_a_standing_train_leaves_at_its_departure_time_and_arrives_at_the_next_arrival(network):
    ahead = [StopTime("A02S", 990, 1_040), StopTime("A03S", 1_100, 1_110)]
    r = trains.build_record("ace", obs("A02S", STOPPED_AT, ahead=ahead), network, None)
    assert (r["from"], r["to"], r["t0"], r["t1"]) == ("A02", "A03", 1_040, 1_100)
    assert r["id"] == "ace:t1" and r["dir"] == "S" and r["route"] == "A"
    assert r["path"][0] == [-73.99, 40.7] and r["path"][-1] == [-73.98, 40.7]


def test_a_standing_train_whose_stop_is_no_longer_listed_leaves_now(network):
    ahead = [StopTime("A03S", 1_100, None)]
    r = trains.build_record("ace", obs("A02S", STOPPED_AT, ahead=ahead, ts=1_000), network, None)
    assert (r["from"], r["to"], r["t0"], r["t1"]) == ("A02", "A03", 1_000, 1_100)


def test_a_train_at_the_end_of_its_line_does_not_move(network):
    r = trains.build_record("ace", obs("A04N", STOPPED_AT), network, None)
    assert (r["from"], r["to"]) == ("A04", "A04")
    assert r["path"] == [[-73.97, 40.7]]


def test_a_moving_train_with_no_history_waits_at_the_station_it_is_heading_for(network):
    ahead = [StopTime("A03S", 1_090, None)]
    r = trains.build_record("ace", obs("A03S", IN_TRANSIT_TO, ahead=ahead), network, None)
    assert (r["from"], r["to"], r["t1"]) == ("A03", "A03", 1_090)
    assert len(r["path"]) == 1


def test_a_moving_train_knows_where_it_came_from_when_the_last_poll_saw_the_stop_before(network):
    standing = trains.build_record(
        "ace",
        obs("A02S", STOPPED_AT, ahead=[StopTime("A03S", 1_100, None)], seq=10, ts=1_000),
        network,
        None,
    )
    moving = obs("A03S", IN_TRANSIT_TO, ahead=[StopTime("A03S", 1_100, None)], seq=11, ts=1_050)
    r = trains.build_record("ace", moving, network, standing)
    assert (r["from"], r["to"], r["t0"], r["t1"]) == ("A02", "A03", 1_050, 1_100)


def test_a_moving_train_keeps_its_stretch_on_later_polls(network):
    first = trains.build_record(
        "ace",
        obs("A02S", STOPPED_AT, ahead=[StopTime("A03S", 1_100, None)], seq=10, ts=1_000),
        network,
        None,
    )
    en_route = trains.build_record(
        "ace",
        obs("A03S", IN_TRANSIT_TO, ahead=[StopTime("A03S", 1_100, None)], seq=11, ts=1_040),
        network,
        first,
    )
    later = trains.build_record(
        "ace",
        obs("A03S", IN_TRANSIT_TO, ahead=[StopTime("A03S", 1_105, None)], seq=11, ts=1_070),
        network,
        en_route,
    )
    assert (later["from"], later["to"]) == ("A02", "A03")
    assert (later["t0"], later["t1"]) == (en_route["t0"], 1_105)  # a new arrival, the old start


def test_a_gap_in_stops_means_the_departure_is_not_known(network):
    before = trains.build_record(
        "ace", obs("A01S", STOPPED_AT, ahead=[StopTime("A02S", 1_020, None)], seq=5), network, None
    )
    r = trains.build_record(
        "ace",
        obs("A04S", IN_TRANSIT_TO, ahead=[StopTime("A04S", 1_300, None)], seq=8, ts=1_200),
        network,
        before,
    )
    assert (r["from"], r["to"]) == ("A04", "A04")


def test_a_train_at_an_unknown_stop_is_left_out(network):
    assert trains.build_record("ace", obs("Z99N", STOPPED_AT), network, None) is None


def test_every_segment_lasts_at_least_the_minimum(network):
    ahead = [StopTime("A02S", None, 1_000), StopTime("A03S", 1_000, None)]
    r = trains.build_record("ace", obs("A02S", STOPPED_AT, ahead=ahead, ts=1_000), network, None)
    assert r["t1"] - r["t0"] >= trains.MIN_SEGMENT_S


def test_paths_are_cached(network):
    assert network.path("A", "A01", "A04") is network.path("A", "A01", "A04")


# ---- what changed between polls ---------------------------------------------------------------


def rec(i: str, **kw) -> dict:
    return {"id": i, "route": "A", "from": "A01", "to": "A02", "t0": 100, "t1": 200} | kw


def test_diff_reports_new_moved_and_gone_trains():
    previous = {"a": rec("a"), "b": rec("b"), "c": rec("c")}
    current = {"a": rec("a"), "b": rec("b", to="A03"), "d": rec("d")}
    changed, gone = trains.diff(previous, current)
    assert sorted(r["id"] for r in changed) == ["b", "d"]
    assert gone == ["c"]


def test_small_timing_shifts_are_not_reported():
    previous = {"a": rec("a")}
    assert trains.diff(previous, {"a": rec("a", t1=200 + trains.TIME_TOLERANCE_S)}) == ([], [])
    changed, _ = trains.diff(previous, {"a": rec("a", t1=200 + trains.TIME_TOLERANCE_S + 1)})
    assert [r["id"] for r in changed] == ["a"]


def test_build_feed_counts_the_trains_it_leaves_out(network):
    records, skipped = trains.build_feed(
        "ace",
        [
            obs("A02S", STOPPED_AT, trip="ok"),
            obs("H19N", STOPPED_AT, trip="bad1"),
            obs("H19S", STOPPED_AT, trip="bad2"),
        ],
        network,
        {},
    )
    assert list(records) == ["ace:ok"]
    assert skipped == {"unknown stop H19N": 1, "unknown stop H19S": 1}
