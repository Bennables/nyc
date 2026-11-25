from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

import redis.asyncio as aredis
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import StreamingResponse
from starlette.middleware.sessions import SessionMiddleware

from . import accounts, auth, commutes_api, repo
from .buses import group_slug
from .cache import ResponseCache, make_client
from .db import make_pool
from .hub import LiveHub, LiveListener
from .live import LiveKeys
from .notify import Notifier, make_notifier
from .predictions import PredictionStore
from .schemas import BusStopOut, RouteOut, StationOut, StopHit
from .settings import Settings

log = logging.getLogger("uvicorn.error")

# Browsers must revalidate on every use. A long max-age would keep serving an old response shape
# after a deploy (this once left clients with routes missing fields the UI relies on); the ETag
# keeps revalidation cheap, since an unchanged body answers with a bodyless 304.
CACHE_CONTROL = "no-cache"
GEOJSON = "application/geo+json"


# The most cells one request may ask for. The browser asks for at most 25 at a time.
MAX_CELLS_PER_REQUEST = 40

_EMPTY_COLLECTION = b'{"type":"FeatureCollection","features":[]}'


def _dump(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def _parse_cells(text: str) -> list[tuple[int, int]]:
    """Read 'x:y,x:y' into cell pairs, without repeats and in the order given."""
    cells: dict[tuple[int, int], None] = {}
    for part in text.split(","):
        x, sep, y = part.strip().partition(":")
        try:
            if not sep:
                raise ValueError(part)
            cells[(int(x), int(y))] = None
        except ValueError:
            raise HTTPException(
                status_code=422, detail=f"Not a cell, expected x:y: {part!r}"
            ) from None
    if len(cells) > MAX_CELLS_PER_REQUEST:
        raise HTTPException(
            status_code=422, detail=f"At most {MAX_CELLS_PER_REQUEST} cells per request"
        )
    return list(cells)


def create_app(settings: Settings | None = None, *, notifier: Notifier | None = None) -> FastAPI:
    cfg = settings or Settings()
    secret = cfg.session_secret
    if not secret:
        # Sign-in still works, but every restart signs everyone out: set SESSION_SECRET.
        secret = secrets.token_urlsafe(32)
        log.warning("SESSION_SECRET is not set, so sessions end when the API restarts")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = make_pool(cfg)
        client = make_client(cfg.redis_url)
        hub: LiveHub | None = None
        bus_hubs: dict[str, LiveHub] = {}
        listener: LiveListener | None = None
        # One connection serves every live stream: the trains and each group of buses.
        live_redis = (
            aredis.Redis.from_url(cfg.redis_url, socket_connect_timeout=2, health_check_interval=30)
            if cfg.redis_url
            else None
        )

        if live_redis:
            hub = LiveHub(live_redis, LiveKeys.for_prefix(cfg.cache_prefix))
        try:
            with pool.connection() as conn:
                version = repo.dataset_version(conn)
            if version is None:
                raise RuntimeError("No dataset in Postgres. Run: uv run python -m app.loader")

            def db_version() -> int:
                with pool.connection() as c:
                    return repo.dataset_version(c) or 0

            app.state.pool = pool
            app.state.settings = cfg
            app.state.secret = secret
            app.state.notifier = notifier or make_notifier(cfg)
            app.state.predictions = (
                PredictionStore(client, cfg.cache_prefix, cfg.live_ttl_s)
                if client is not None
                else None
            )
            app.state.cache = ResponseCache(client, cfg.cache_prefix, db_version)
            app.state.live = hub
            if live_redis and hub:
                with pool.connection() as c:
                    names = repo.bus_group_names(c)
                bus_hubs = {
                    name: LiveHub(
                        live_redis, LiveKeys.for_bus_group(cfg.cache_prefix, group_slug(name))
                    )
                    for name in names
                }
                listener = LiveListener(live_redis, [hub, *bus_hubs.values()])
                await listener.start()
            app.state.live_buses = bus_hubs
            yield
        finally:
            if listener:
                await listener.stop()
            if live_redis:
                await live_redis.aclose()
            pool.close()
            if client is not None:
                client.close()

    def _revalidated(request: Request, body: bytes, media: str) -> Response:
        """Send `body` with an ETag, or an empty 304 if the browser already has this exact body."""
        etag = f'W/"{hashlib.sha1(body).hexdigest()[:20]}"'
        headers = {"Cache-Control": CACHE_CONTROL, "ETag": etag}
        if etag in (request.headers.get("if-none-match") or ""):
            return Response(status_code=304, headers=headers)
        return Response(body, media_type=media, headers=headers)

    app = FastAPI(title="NYC Transit API", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="session",
        same_site="lax",
        https_only=cfg.public_url.startswith("https://"),
        max_age=14 * 24 * 3600,
    )
    app.add_middleware(auth.RequireJson)
    app.include_router(accounts.router)
    app.include_router(commutes_api.router)

    def cached(request: Request, name: str, build: Callable[[Any], Any], media: str) -> Response:
        """Serve `build(conn)` as JSON, through the Redis cache."""

        def render() -> bytes:
            with request.app.state.pool.connection() as conn:
                return _dump(build(conn))

        return _revalidated(request, request.app.state.cache.get_or_build(name, render), media)

    @app.get("/api/health")
    def health(request: Request) -> dict[str, str]:
        with request.app.state.pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/api/live/trains")
    async def live_trains(request: Request) -> StreamingResponse:
        """Live subway trains as server-sent events: a snapshot, then updates (see app/hub.py).

        The trains come from Redis, put there by the ingest worker (`python -m app.ingest`). With
        the worker not running the stream still opens, and shows no trains until it starts.
        """
        hub: LiveHub | None = request.app.state.live
        if hub is None:
            raise HTTPException(status_code=503, detail="Live trains need Redis (set REDIS_URL)")
        return StreamingResponse(
            hub.events(),
            media_type="text/event-stream",
            # no-transform keeps proxies from buffering or compressing the stream.
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/live/buses/{group}")
    async def live_buses(group: str, request: Request) -> StreamingResponse:
        """Live buses of one route group (such as "Brooklyn local") as server-sent events.

        Buses are streamed a group at a time, so a browser receives only the groups it shows. The
        events are the same as for trains (see app/hub.py), and the buses are in the `trains` field.
        """
        if not (hubs := request.app.state.live_buses):
            raise HTTPException(status_code=503, detail="Live buses need Redis (set REDIS_URL)")
        if (bus_hub := hubs.get(group)) is None:
            raise HTTPException(status_code=404, detail=f"Unknown bus group {group!r}")
        return StreamingResponse(
            bus_hub.events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/routes", response_model=list[RouteOut])
    def list_routes(request: Request) -> Response:
        return cached(request, "routes", repo.routes, "application/json")

    @app.get("/api/stations")
    def stations_geojson(request: Request) -> Response:
        return cached(request, "stations", repo.stations_geojson, GEOJSON)

    @app.get("/api/summary")
    def summary(request: Request) -> Response:
        return cached(request, "summary", repo.summary, "application/json")

    @app.get("/api/subway/lines")
    def subway_lines(request: Request) -> Response:
        return cached(request, "subway-lines", repo.subway_lines_geojson, GEOJSON)

    # Bus data is loaded on request, so a page load does not carry thousands of stops and lines.

    @app.get("/api/bus/routes/{route_id}/line")
    def bus_route_line(route_id: str, request: Request) -> Response:
        """The line shapes of one bus route, loaded when the user picks the route."""
        with request.app.state.pool.connection() as conn:
            if not repo.is_bus_route(conn, route_id):
                raise HTTPException(status_code=404, detail=f"Unknown bus route {route_id!r}")
        return cached(
            request,
            f"bus-line:{route_id}",
            lambda conn: repo.bus_route_lines_geojson(conn, route_id),
            GEOJSON,
        )

    @app.get("/api/bus/groups/{group}/lines")
    def bus_group_lines(group: str, request: Request) -> Response:
        """The line shapes of every route in one bus group, loaded when the group is opened."""
        with request.app.state.pool.connection() as conn:
            if not repo.is_bus_group(conn, group):
                raise HTTPException(status_code=404, detail=f"Unknown bus group {group!r}")
        return cached(
            request,
            f"bus-group-lines:{group}",
            lambda conn: repo.bus_group_lines_geojson(conn, group),
            GEOJSON,
        )

    def _cell_body(request: Request, cell_x: int, cell_y: int) -> bytes:
        """The GeoJSON body of one grid cell.

        Cells outside the area that has stops are answered as empty without being stored, so
        requests for made-up cells cannot fill the cache.
        """
        extent_body = request.app.state.cache.get_or_build(
            "bus-cell-extent", lambda: _extent_json(request)
        )
        extent = json.loads(extent_body)
        inside = (
            extent is not None
            and extent["min_x"] <= cell_x <= extent["max_x"]
            and extent["min_y"] <= cell_y <= extent["max_y"]
        )
        if not inside:
            return _EMPTY_COLLECTION

        def render() -> bytes:
            with request.app.state.pool.connection() as conn:
                return _dump(repo.bus_stops_cell_geojson(conn, cell_x, cell_y))

        return request.app.state.cache.get_or_build(f"bus-cell:{cell_x}:{cell_y}", render)

    @app.get("/api/bus/stops/cells/{cell_x}/{cell_y}")
    def bus_stops_in_cell(cell_x: int, cell_y: int, request: Request) -> Response:
        """The bus stops in one grid cell (1/20 degree square, see migration 0002).

        Cells are fixed, so every client asks for the same ones and Redis can keep each.
        """
        return _revalidated(request, _cell_body(request, cell_x, cell_y), GEOJSON)

    @app.get("/api/bus/stops/cells")
    def bus_stops_in_cells(
        request: Request,
        cells: str = Query(
            description="Comma-separated cells, each written x:y, for example 'x:y,x:y'",
            max_length=1000,
        ),
    ) -> Response:
        """Several grid cells in one request, as {"cells": {"x:y": <that cell's GeoJSON>}}.

        This is what the browser uses, so that a new area of the map costs one request, not one
        per cell. Every cell asked for is in the answer, empty ones included, so the browser can
        tell "no stops here" from "not loaded". Each cell is cached on its own, exactly as in the
        single-cell endpoint, so the two share cache entries.
        """
        wanted = _parse_cells(cells)
        parts = [
            b'"%d:%d":%s' % (x, y, _cell_body(request, x, y))  # a cell body is JSON already
            for x, y in wanted
        ]
        return _revalidated(request, b'{"cells":{' + b",".join(parts) + b"}}", "application/json")

    def _extent_json(request: Request) -> bytes:
        with request.app.state.pool.connection() as conn:
            return _dump(repo.bus_cell_extent(conn))

    @app.get("/api/search/stops", response_model=list[StopHit])
    def search_stops(
        request: Request,
        q: str = Query(min_length=2, max_length=60),
        limit: int = Query(8, ge=1, le=20),
    ) -> list[StopHit]:
        """Bus stops by name. Stops are not all in the browser, so the server searches them."""
        with request.app.state.pool.connection() as conn:
            return repo.search_bus_stops(conn, q, limit)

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
