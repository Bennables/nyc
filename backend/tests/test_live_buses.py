"""Parsing the bus feed and turning its buses into animatable records. No services needed."""

from __future__ import annotations

import pytest

from app import buses, realtime
from app.buses import MAX_AGE_S
from app.realtime import BusObservation
from app.segments import distance_m
from tests.live_helpers import bus_feed_bytes, bus_network

NOW = 1_000.0


def obs(ts: int = 990, lon: float = -73.995, lat: float = 40.70, **kw) -> BusObservation:
    base = dict(vehicle_id="MTA NYCT_1", route_id="M1", lon=lon, lat=lat, bearing=90.0)
    return BusObservation(**(base | {"timestamp": ts} | kw))


# ---- parsing ----------------------------------------------------------------------------------
def test_parse_reads_each_buses_position_route_heading_and_time():
    data = bus_feed_bytes(
        [{"id": "MTA NYCT_9", "route": "B12", "lon": -73.9, "lat": 40.6, "bearing": 45}]
    )
    (o,) = realtime.parse_vehicle_positions(data)
    assert (o.vehicle_id, o.route_id, o.timestamp) == ("MTA NYCT_9", "B12", 990)
    assert (round(o.lon, 3), round(o.lat, 3), o.bearing) == (-73.9, 40.6, 45.0)


def test_a_bus_without_a_heading_is_kept_with_none():
    (o,) = realtime.parse_vehicle_positions(
        bus_feed_bytes([{"id": "a", "lon": -73.9, "lat": 40.6}])
    )
    assert o.bearing is None


def test_buses_missing_an_id_route_or_time_are_ignored():
    data = bus_feed_bytes(
        [
            {"id": "", "lon": -73.9, "lat": 40.6},
            {"id": "b", "route": "", "lon": -73.9, "lat": 40.6},
            {"id": "c", "lon": -73.9, "lat": 40.6, "ts": 0},
        ]
    )
    assert realtime.parse_vehicle_positions(data) == []


def test_garbage_is_rejected():
    with pytest.raises(ValueError, match="not a GTFS-realtime feed"):
        realtime.parse_vehicle_positions(b"<html>503 Service Unavailable</html>")


# ---- records ----------------------------------------------------------------------------------
def test_a_bus_seen_for_the_first_time_stands_where_it_reported():
    rec = buses.build_record(obs(), bus_network(), None, NOW)
    assert rec is not None
    assert rec["id"] == "bus:MTA NYCT_1" and rec["route"] == "M1" and rec["bearing"] == 90
    assert rec["path"] == [[-73.995, 40.7]]
    assert (rec["t0"], rec["t1"], rec["ts"]) == (990, 990, 990)


def test_a_bus_that_has_moved_since_its_last_report_travels_between_the_two_along_its_line():
    net = bus_network()
    first = buses.build_record(obs(ts=960, lon=-74.0), net, None, NOW)
    rec = buses.build_record(obs(ts=990, lon=-73.997), net, first, NOW)  # about 250 m in 30 s
    assert rec is not None
    assert (rec["t0"], rec["t1"]) == (960, 990)
    assert rec["path"][0] == [-74.0, 40.7] and rec["path"][-1] == [-73.997, 40.7]


def test_the_path_follows_the_line_round_a_bend_instead_of_cutting_the_corner():
    from app.buses import BusNetwork
    from app.segments import Polyline

    bend = Polyline([(-74.0, 40.70), (-73.995, 40.70), (-73.995, 40.704)])
    net = BusNetwork({"M1": [bend]}, {"M1": "Manhattan local"})
    first = buses.build_record(obs(ts=930, lon=-74.0, lat=40.70), net, None, NOW)
    rec = buses.build_record(obs(ts=990, lon=-73.995, lat=40.704), net, first, NOW)
    assert [-73.995, 40.7] in rec["path"]


def test_a_route_with_no_line_shape_gets_a_straight_path():
    net = bus_network()
    first = buses.build_record(obs(route_id="B1", ts=960, lon=-74.0), net, None, NOW)
    rec = buses.build_record(obs(route_id="B1", ts=990, lon=-73.997), net, first, NOW)
    assert rec["path"] == [[-74.0, 40.7], [-73.997, 40.7]]


def test_a_bus_that_has_not_moved_does_not_move():
    net = bus_network()
    first = buses.build_record(obs(ts=960), net, None, NOW)
    rec = buses.build_record(obs(ts=990, lon=-73.995 + 0.00001), net, first, NOW)
    assert len(rec["path"]) == 1 and rec["t0"] == rec["t1"] == 990


def test_a_report_that_is_too_far_from_the_last_one_in_time_is_not_joined_to_it():
    net = bus_network()
    first = buses.build_record(obs(ts=700, lon=-74.0), net, None, NOW)
    rec = buses.build_record(obs(ts=990, lon=-73.99), net, first, NOW)
    assert len(rec["path"]) == 1


def test_a_jump_in_position_is_not_animated():
    net = bus_network()
    first = buses.build_record(obs(ts=980, lon=-74.0), net, None, NOW)
    rec = buses.build_record(obs(ts=990, lon=-73.98), net, first, NOW)  # about 1.7 km in 10 s
    assert len(rec["path"]) == 1


def test_a_second_look_at_the_same_report_changes_nothing():
    net = bus_network()
    first = buses.build_record(obs(), net, None, NOW)
    assert buses.build_record(obs(), net, first, NOW) is first


def test_buses_on_unknown_routes_and_buses_that_stopped_reporting_are_left_out():
    net = bus_network()
    assert buses.build_record(obs(route_id="ZZ"), net, None, NOW) is None
    assert buses.build_record(obs(ts=int(NOW) - MAX_AGE_S - 1), net, None, NOW) is None


def test_the_path_is_never_longer_than_the_detour_limit_allows():
    net = bus_network()
    first = buses.build_record(obs(ts=960, lon=-74.0), net, None, NOW)
    rec = buses.build_record(obs(ts=990, lon=-73.997), net, first, NOW)
    path = rec["path"]
    length = sum(distance_m(tuple(a), tuple(b)) for a, b in zip(path, path[1:], strict=False))
    assert length <= buses.MAX_DETOUR * distance_m((-74.0, 40.7), (-73.997, 40.7)) + 5


def test_a_line_that_loops_the_long_way_round_is_not_followed():
    from app.buses import BusNetwork
    from app.segments import Polyline

    # Two points 250 m apart on a line that goes 2 km round a loop to get from one to the other.
    loop = Polyline([(-74.0, 40.70), (-74.0, 40.718), (-73.997, 40.718), (-73.997, 40.70)])
    net = BusNetwork({"M1": [loop]}, {"M1": "Manhattan local"})
    first = buses.build_record(obs(ts=900, lon=-74.0, lat=40.70), net, None, NOW)
    rec = buses.build_record(obs(ts=990, lon=-73.997, lat=40.70), net, first, NOW)
    assert rec["path"] == [[-74.0, 40.7], [-73.997, 40.7]]


# ---- groups and changes -----------------------------------------------------------------------
def test_group_slugs_are_plain_words_joined_by_dashes():
    assert buses.group_slug("Brooklyn local") == "brooklyn-local"
    assert buses.group_slug("Staten Island express") == "staten-island-express"


def test_each_bus_goes_into_its_routes_group_and_the_rest_are_counted():
    net = bus_network()
    observations = [
        obs(vehicle_id="a", route_id="M1"),
        obs(vehicle_id="b", route_id="B1"),
        obs(vehicle_id="c", route_id="ZZ"),
        obs(vehicle_id="d", route_id="M1", ts=int(NOW) - MAX_AGE_S - 5),
    ]
    by_group, skipped = buses.build_groups(observations, net, {}, NOW)
    assert {g: sorted(r) for g, r in by_group.items()} == {
        "Manhattan local": ["bus:a"],
        "Brooklyn local": ["bus:b"],
    }
    assert skipped == {"unknown route": 1, "stale": 1}


def test_diff_reports_new_reports_new_buses_and_buses_that_left():
    old = {"bus:a": {"ts": 1, "route": "M1"}, "bus:b": {"ts": 1, "route": "M1"}}
    new = {
        "bus:a": {"ts": 2, "route": "M1"},
        "bus:b": {"ts": 1, "route": "M1"},
        "bus:c": {"ts": 1, "route": "M1"},
    }
    changed, gone = buses.diff(old, new)
    assert sorted(r["ts"] for r in changed) == [1, 2] and gone == []
    changed, gone = buses.diff(new, {"bus:a": new["bus:a"]})
    assert changed == [] and sorted(gone) == ["bus:b", "bus:c"]
