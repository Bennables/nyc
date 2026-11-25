"""Reads an MTA GTFS-realtime feed into one observation per train that is on the line.

The subway feeds carry two entity kinds for each running trip: a vehicle (the stop it is at or
heading to, and a status) and a trip update (the stops still ahead, with times). A trip that has
a trip update and no vehicle has not left its terminal, so it is not on the map yet and gives no
observation. Its predicted stops are still read, as a `TripPrediction`, because a commute may
board it. This module only parses. Turning an observation into a position is `trains.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from google.transit import gtfs_realtime_pb2 as pb

# Subway feed name -> path under the MTA's feed address. These need no API key. The name is part of
# every train id, and each feed's trains are stored under their own Redis key (see app/live.py).
SUBWAY_FEEDS: Mapping[str, str] = {
    "123456s": "nyct%2Fgtfs",
    "ace": "nyct%2Fgtfs-ace",
    "bdfm": "nyct%2Fgtfs-bdfm",
    "g": "nyct%2Fgtfs-g",
    "jz": "nyct%2Fgtfs-jz",
    "nqrw": "nyct%2Fgtfs-nqrw",
    "l": "nyct%2Fgtfs-l",
    "si": "nyct%2Fgtfs-si",
}

STOPPED_AT = "STOPPED_AT"
INCOMING_AT = "INCOMING_AT"
IN_TRANSIT_TO = "IN_TRANSIT_TO"


@dataclass(frozen=True, slots=True)
class StopPrediction:
    stop_id: str  # a platform id such as "H11S"
    arrival: int | None  # epoch seconds
    departure: int | None


@dataclass(frozen=True, slots=True)
class Observation:
    trip_id: str
    route_id: str
    stop_id: str  # the platform the vehicle is at or heading to
    status: str  # STOPPED_AT, INCOMING_AT or IN_TRANSIT_TO
    stop_sequence: int
    timestamp: int  # when the vehicle last reported, epoch seconds
    upcoming: tuple[StopPrediction, ...]  # the stops still ahead, in order


def _stop_prediction(u: pb.TripUpdate.StopTimeUpdate) -> StopPrediction:
    return StopPrediction(
        stop_id=u.stop_id,
        arrival=u.arrival.time if u.HasField("arrival") and u.arrival.time else None,
        departure=u.departure.time if u.HasField("departure") and u.departure.time else None,
    )


@dataclass(frozen=True, slots=True)
class TripPrediction:
    """The stops a trip is still to call at, with the times the feed predicts for them."""

    trip_id: str
    route_id: str
    stops: tuple[StopPrediction, ...]  # in the order the trip calls at them


def _message(data: bytes) -> pb.FeedMessage:
    message = pb.FeedMessage()
    try:
        message.ParseFromString(data)
    except Exception as e:  # protobuf raises its own DecodeError type
        raise ValueError(f"not a GTFS-realtime feed: {e}") from e
    return message


def _trip_predictions(message: pb.FeedMessage) -> list[TripPrediction]:
    predictions = []
    for entity in message.entity:
        if not entity.HasField("trip_update"):
            continue
        tu = entity.trip_update
        stops = tuple(_stop_prediction(u) for u in tu.stop_time_update)
        if stops:
            predictions.append(TripPrediction(tu.trip.trip_id, tu.trip.route_id, stops))
    return predictions


def _observations(
    message: pb.FeedMessage, predictions: Sequence[TripPrediction]
) -> list[Observation]:
    upcoming = {p.trip_id: p.stops for p in predictions}
    observations: list[Observation] = []
    for entity in message.entity:
        if not entity.HasField("vehicle"):
            continue
        v = entity.vehicle
        trip_id = v.trip.trip_id
        if not trip_id or not v.stop_id or not v.timestamp:
            continue
        observations.append(
            Observation(
                trip_id=trip_id,
                route_id=v.trip.route_id,
                stop_id=v.stop_id,
                status=pb.VehiclePosition.VehicleStopStatus.Name(v.current_status),
                stop_sequence=v.current_stop_sequence,
                timestamp=v.timestamp,
                upcoming=upcoming.get(trip_id, ()),
            )
        )
    return observations


def parse_feed(data: bytes) -> list[Observation]:
    """Every train the feed has a vehicle for. Raises ValueError if `data` is not a feed."""
    message = _message(data)
    return _observations(message, _trip_predictions(message))


def parse_trip_predictions(data: bytes) -> list[TripPrediction]:
    """The predicted stops of every trip in the feed, those that have not left included.

    Raises ValueError if `data` is not a feed.
    """
    return _trip_predictions(_message(data))


def parse_subway_feed(data: bytes) -> tuple[list[Observation], list[TripPrediction]]:
    """Both of the above from one reading of the feed. Raises ValueError if it is not one."""
    message = _message(data)
    predictions = _trip_predictions(message)
    return _observations(message, predictions), predictions


@dataclass(frozen=True, slots=True)
class BusObservation:
    """One bus as the Bus Time vehicle positions feed reports it."""

    vehicle_id: str  # such as "MTA NYCT_9775"
    route_id: str  # the same ids as the static data's route table
    lon: float
    lat: float
    bearing: float | None  # degrees clockwise from north
    timestamp: int  # when the bus last reported, epoch seconds


def parse_vehicle_positions(data: bytes) -> list[BusObservation]:
    """Every bus with a position, a route and a report time.

    Raises ValueError if `data` is not a feed.

    Unlike the subway feeds, buses report where they are, so there is nothing to join and no
    stop to look up. A vehicle without a position or a time is left out.
    """
    out: list[BusObservation] = []
    for entity in _message(data).entity:
        if not entity.HasField("vehicle"):
            continue
        v = entity.vehicle
        if not (v.vehicle.id and v.trip.route_id and v.timestamp and v.HasField("position")):
            continue
        out.append(
            BusObservation(
                vehicle_id=v.vehicle.id,
                route_id=v.trip.route_id,
                lon=v.position.longitude,
                lat=v.position.latitude,
                bearing=v.position.bearing if v.position.HasField("bearing") else None,
                timestamp=v.timestamp,
            )
        )
    return out
