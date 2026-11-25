"""Builders and stand-ins for the prediction tests: feeds with trip updates, a fake fetch, a clock.

`feed_bytes` in live_helpers only writes trip updates whose stops all have a time, and always
sets a route. The prediction parser must also cope with absent, zero and delay-only times, so this
module writes the protobuf by hand.
"""

from __future__ import annotations

from google.transit import gtfs_realtime_pb2 as pb

# A stop time as `trip_feed` takes it: None leaves the field out of the feed, an int is the time,
# and {"delay": n} is a field that carries a delay and no time.
Time = int | None | dict


def _set_time(event: pb.TripUpdate.StopTimeEvent, value: Time) -> None:
    if isinstance(value, dict):
        event.delay = value["delay"]
    else:
        event.time = value  # a zero time is present in the feed, and means "no time"


def trip_feed(
    trips: list[dict] = (),
    vehicles: list[dict] = (),
    *,
    timestamp: int = 1_700_000_000,
) -> bytes:
    """A feed with one trip update per trip, then one vehicle position per vehicle.

    A trip is {"trip": id, "route": id or None to leave it out (default "A"), "stops": [(stop_id,
    arrival, departure), ...]}. A vehicle is {"trip": id, "route": id, "stop": id, "status": name}.
    """
    msg = pb.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = timestamp
    n = 0
    for t in trips:
        n += 1
        e = msg.entity.add()
        e.id = str(n)
        e.trip_update.trip.trip_id = t["trip"]
        if t.get("route", "A") is not None:
            e.trip_update.trip.route_id = t.get("route", "A")
        for stop_id, arrival, departure in t["stops"]:
            u = e.trip_update.stop_time_update.add()
            u.stop_id = stop_id
            if arrival is not None:
                _set_time(u.arrival, arrival)
            if departure is not None:
                _set_time(u.departure, departure)
    for v in vehicles:
        n += 1
        e = msg.entity.add()
        e.id = str(n)
        e.vehicle.trip.trip_id = v["trip"]
        e.vehicle.trip.route_id = v.get("route", "A")
        e.vehicle.stop_id = v["stop"]
        e.vehicle.current_status = pb.VehiclePosition.VehicleStopStatus.Value(
            v.get("status", "STOPPED_AT")
        )
        e.vehicle.current_stop_sequence = v.get("seq", 1)
        e.vehicle.timestamp = v.get("ts", 990)
    return msg.SerializeToString()


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class Feeds:
    """Stands in for the MTA: whatever is set here is what each feed fetch returns or raises."""

    def __init__(self) -> None:
        self.data: dict[str, bytes | Exception] = {}

    def __call__(self, feed: str) -> bytes:
        result = self.data[feed]
        if isinstance(result, Exception):
            raise result
        return result
