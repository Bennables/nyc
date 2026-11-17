from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

Mode = Literal["subway", "bus"]


class RouteOut(BaseModel):
    id: str
    mode: Mode
    group: str
    short_name: str
    long_name: str
    description: str
    color: str
    text_color: str
    is_express_variant: bool


class TransferOut(BaseModel):
    """An official MTA walking transfer between two subway stations."""

    station_id: str
    station_name: str
    min_transfer_time: int
    route_ids: list[str]


class NearbyOut(BaseModel):
    """A stop or station within walking distance that adds a route (derived by proximity)."""

    mode: Mode
    id: str
    name: str
    lat: float
    lon: float
    distance_m: float
    min_transfer_time: int  # seconds, same unit as the official transfers
    route_ids: list[str]


class StationOut(BaseModel):
    id: str
    name: str
    lat: float
    lon: float
    route_ids: list[str]
    transfers: list[TransferOut]
    nearby: list[NearbyOut]


class BusStopOut(BaseModel):
    id: str
    name: str
    lat: float
    lon: float
    route_ids: list[str]
    nearby: list[NearbyOut]


class StopHit(BaseModel):
    """A bus stop found by name search."""

    id: str
    name: str
    lat: float
    lon: float
    route_ids: list[str]


class SummaryOut(BaseModel):
    subway_routes: int
    bus_routes: int
    subway_stations: int
    bus_stops: int
