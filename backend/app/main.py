from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .gtfs import Dataset, Mode, Route, load_dataset

log = logging.getLogger("uvicorn.error")

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GTFS_DIR = REPO_ROOT / "gtfs_subway"
DEFAULT_BUS_DIR = REPO_ROOT / "gtfs_busco"
CACHE_HEADERS = {"Cache-Control": "public, max-age=3600"}  # static feed, changes ~quarterly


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
    station_id: str
    station_name: str
    min_transfer_time: int
    route_ids: list[str]


class StationOut(BaseModel):
    id: str
    name: str
    lat: float
    lon: float
    route_ids: list[str]
    transfers: list[TransferOut]


def _route_out(r: Route) -> RouteOut:
    return RouteOut(**{f: getattr(r, f) for f in RouteOut.model_fields})


def _station_out(ds: Dataset, station_id: str) -> StationOut:
    s = ds.stations[station_id]
    return StationOut(
        id=s.id,
        name=s.name,
        lat=s.lat,
        lon=s.lon,
        route_ids=list(s.route_ids),
        transfers=[
            TransferOut(
                station_id=t.to_station_id,
                station_name=ds.stations[t.to_station_id].name,
                min_transfer_time=t.min_transfer_time,
                route_ids=list(ds.stations[t.to_station_id].route_ids),
            )
            for t in s.transfers
        ],
    )


def _resolve_bus_dir(explicit: Path | None) -> Path | None:
    """Bus data is optional: use it when the folder exists, otherwise serve the subway alone."""
    bus_dir = explicit or Path(os.environ.get("GTFS_BUS_DIR", DEFAULT_BUS_DIR))
    if (bus_dir / "stops.txt").is_file():
        return bus_dir
    log.warning("No bus GTFS feed at %s; serving subway data only", bus_dir)
    return None


def create_app(gtfs_dir: Path | None = None, bus_dir: Path | None = None) -> FastAPI:
    directory = gtfs_dir or Path(os.environ.get("GTFS_DIR", DEFAULT_GTFS_DIR))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.dataset = load_dataset(directory, _resolve_bus_dir(bus_dir))
        yield

    app = FastAPI(title="NYC Transit API", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    def dataset(request: Request) -> Dataset:
        return request.app.state.dataset

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/routes", response_model=list[RouteOut])
    def list_routes(request: Request) -> JSONResponse:
        ds = dataset(request)
        body = [
            _route_out(r).model_dump()
            for r in sorted(ds.routes.values(), key=lambda r: r.sort_order)
        ]
        return JSONResponse(body, headers=CACHE_HEADERS)

    @app.get("/api/stations")
    def stations_geojson(request: Request) -> JSONResponse:
        ds = dataset(request)
        features: list[dict[str, Any]] = [
            {
                "type": "Feature",
                "id": s.id,
                "geometry": {"type": "Point", "coordinates": [s.lon, s.lat]},
                "properties": {
                    "id": s.id,
                    "name": s.name,
                    "route_ids": list(s.route_ids),
                    "has_transfers": bool(s.transfers),
                },
            }
            for s in ds.stations.values()
        ]
        return JSONResponse(
            {"type": "FeatureCollection", "features": features},
            media_type="application/geo+json",
            headers=CACHE_HEADERS,
        )

    @app.get("/api/bus/stops")
    def bus_stops_geojson(request: Request) -> JSONResponse:
        ds = dataset(request)
        features: list[dict[str, Any]] = [
            {
                "type": "Feature",
                "id": s.id,
                "geometry": {"type": "Point", "coordinates": [s.lon, s.lat]},
                "properties": {"id": s.id, "name": s.name, "route_ids": list(s.route_ids)},
            }
            for s in ds.bus_stops.values()
        ]
        return JSONResponse(
            {"type": "FeatureCollection", "features": features},
            media_type="application/geo+json",
            headers=CACHE_HEADERS,
        )

    @app.get("/api/stations/{station_id}", response_model=StationOut)
    def get_station(station_id: str, request: Request) -> JSONResponse:
        ds = dataset(request)
        if station_id not in ds.stations:
            raise HTTPException(status_code=404, detail=f"Unknown station {station_id!r}")
        return JSONResponse(_station_out(ds, station_id).model_dump(), headers=CACHE_HEADERS)

    @app.get("/api/lines")
    def lines_geojson(request: Request) -> JSONResponse:
        ds = dataset(request)
        features: list[dict[str, Any]] = [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [list(c) for c in line.coords]},
                "properties": {
                    "route_id": line.route_id,
                    "mode": ds.routes[line.route_id].mode,
                    "color": ds.routes[line.route_id].color,
                },
            }
            for line in ds.lines
        ]
        return JSONResponse(
            {"type": "FeatureCollection", "features": features},
            media_type="application/geo+json",
            headers=CACHE_HEADERS,
        )

    return app


app = create_app()
