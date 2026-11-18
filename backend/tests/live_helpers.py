"""Builders for synthetic realtime feeds and a tiny subway, shared by the live-train tests."""

from __future__ import annotations

from google.transit import gtfs_realtime_pb2 as pb

from app.buses import BusNetwork
from app.segments import Polyline
from app.trains import Network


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


# A line running east along latitude 40.70 with four stations on it.
EAST = Polyline([(-74.00, 40.70), (-73.99, 40.70), (-73.98, 40.70), (-73.97, 40.70)])
STATIONS = {
    "A01": (-74.00, 40.70),
    "A02": (-73.99, 40.70),
    "A03": (-73.98, 40.70),
    "A04": (-73.97, 40.70),
}


def small_network() -> Network:
    return Network(STATIONS, {"A": [EAST]})


def bus_feed_bytes(buses: list[dict] = ()) -> bytes:
    """A vehicle positions feed. Each bus: id, route, lon, lat, and optionally ts and bearing."""
    msg = pb.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = 1_000
    for n, b in enumerate(buses, 1):
        e = msg.entity.add()
        e.id = str(n)
        e.vehicle.vehicle.id = b["id"]
        e.vehicle.trip.trip_id = b.get("trip", f"trip{n}")
        e.vehicle.trip.route_id = b.get("route", "M1")
        e.vehicle.position.longitude = b["lon"]
        e.vehicle.position.latitude = b["lat"]
        if "bearing" in b:
            e.vehicle.position.bearing = b["bearing"]
        e.vehicle.timestamp = b.get("ts", 990)
    return msg.SerializeToString()


def bus_network() -> BusNetwork:
    """Route M1 runs along EAST, and B1 has no line shape. They are in different groups."""
    return BusNetwork({"M1": [EAST]}, {"M1": "Manhattan local", "B1": "Brooklyn local"})
