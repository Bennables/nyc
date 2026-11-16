from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware

from . import repo
from .cache import ResponseCache, make_client
from .db import make_pool
from .schemas import BusStopOut, RouteOut, StationOut
from .settings import Settings

log = logging.getLogger("uvicorn.error")

# Browsers must revalidate on every use. A long max-age would keep serving an old response shape
# after a deploy (this once left clients with routes missing fields the UI relies on); the ETag
# keeps revalidation cheap, since an unchanged body answers with a bodyless 304.
CACHE_CONTROL = "no-cache"
GEOJSON = "application/geo+json"


def _dump(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = settings or Settings()
        pool = make_pool(cfg)
        client = make_client(cfg.redis_url)
        try:
            with pool.connection() as conn:
                version = repo.dataset_version(conn)
            if version is None:
                raise RuntimeError("No dataset in Postgres. Run: uv run python -m app.loader")

            def db_version() -> int:
                with pool.connection() as c:
                    return repo.dataset_version(c) or 0

            app.state.pool = pool
            app.state.cache = ResponseCache(client, cfg.cache_prefix, db_version)
            yield
        finally:
            pool.close()
            if client is not None:
                client.close()

    app = FastAPI(title="NYC Transit API", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    def cached(request: Request, name: str, build: Callable[[Any], Any], media: str) -> Response:
        """Serve `build(conn)` as JSON, through the Redis cache."""

        def render() -> bytes:
            with request.app.state.pool.connection() as conn:
                return _dump(build(conn))

        body = request.app.state.cache.get_or_build(name, render)
        etag = f'W/"{hashlib.sha1(body).hexdigest()[:20]}"'
        headers = {"Cache-Control": CACHE_CONTROL, "ETag": etag}
        if etag in (request.headers.get("if-none-match") or ""):
            return Response(status_code=304, headers=headers)
        return Response(body, media_type=media, headers=headers)

    @app.get("/api/health")
    def health(request: Request) -> dict[str, str]:
        with request.app.state.pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/api/routes", response_model=list[RouteOut])
    def list_routes(request: Request) -> Response:
        return cached(request, "routes", repo.routes, "application/json")

    @app.get("/api/stations")
    def stations_geojson(request: Request) -> Response:
        return cached(request, "stations", repo.stations_geojson, GEOJSON)

    @app.get("/api/bus/stops")
    def bus_stops_geojson(request: Request) -> Response:
        return cached(request, "bus-stops", repo.bus_stops_geojson, GEOJSON)

    @app.get("/api/lines")
    def lines_geojson(request: Request) -> Response:
        return cached(request, "lines", repo.lines_geojson, GEOJSON)

    @app.get("/api/stations/{station_id}", response_model=StationOut)
    def get_station(station_id: str, request: Request, response: Response) -> StationOut:
        with request.app.state.pool.connection() as conn:
            station = repo.station_detail(conn, station_id)
        if station is None:
            raise HTTPException(status_code=404, detail=f"Unknown station {station_id!r}")
        response.headers["Cache-Control"] = CACHE_CONTROL
        return station

    @app.get("/api/bus/stops/{stop_id}", response_model=BusStopOut)
    def get_bus_stop(stop_id: str, request: Request, response: Response) -> BusStopOut:
        with request.app.state.pool.connection() as conn:
            stop = repo.bus_stop_detail(conn, stop_id)
        if stop is None:
            raise HTTPException(status_code=404, detail=f"Unknown bus stop {stop_id!r}")
        response.headers["Cache-Control"] = CACHE_CONTROL
        return stop

    return app


app = create_app()
