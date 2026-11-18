import json

import psycopg
import pytest
import redis
from fastapi.testclient import TestClient

from app import loader
from app.main import create_app
from app.settings import DEFAULT_BUS_DIRS, DEFAULT_GTFS_DIR

from .conftest import cleanup, new_settings


def _count(settings, table):
    with psycopg.connect(
        settings.database_url, options=f"-c search_path={settings.db_schema}"
    ) as c:
        return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_subway_only_load_leaves_bus_tables_empty(base_settings, feeds_present):
    settings = new_settings(base_settings, "subway")
    try:
        report = loader.run(settings, DEFAULT_GTFS_DIR, ())
        assert report.counts["bus_stop"] == 0 and report.counts["proximity_link"] == 0
        with TestClient(create_app(settings)) as c:
            assert {r["mode"] for r in c.get("/api/routes").json()} == {"subway"}
            assert c.get("/api/bus/stops/cells/0/0").json()["features"] == []
            assert c.get("/api/bus/routes/Q58/line").status_code == 404
            assert c.get("/api/search/stops", params={"q": "av"}).json() == []
            assert c.get("/api/stations/A55").json()["nearby"] == []
    finally:
        cleanup(settings)


def test_reload_is_idempotent_and_bumps_the_version(base_settings, feeds_present):
    bus_dirs = [d for d in DEFAULT_BUS_DIRS if (d / "stops.txt").is_file()]
    if not bus_dirs:
        pytest.skip("no bus feeds present")
    settings = new_settings(base_settings, "reload")
    try:
        first = loader.run(settings, DEFAULT_GTFS_DIR, bus_dirs)
        second = loader.run(settings, DEFAULT_GTFS_DIR, bus_dirs)
        assert second.counts == first.counts
        assert second.version > first.version
        assert _count(settings, "route") == first.counts["route"]
        assert set(first.timings) == {
            "parse feeds",
            "derive links",
            "write postgres",
            "update cache",
        }
        assert _count(settings, "dataset_meta") == 1
    finally:
        cleanup(settings)


def test_api_refuses_to_start_on_an_empty_database(base_settings):
    settings = new_settings(base_settings, "empty")
    try:
        from app.db import make_pool, migrate

        with psycopg.connect(settings.database_url, autocommit=True) as c:
            c.execute(f"CREATE SCHEMA {settings.db_schema}")
        pool = make_pool(settings, max_size=1)
        with pool.connection() as conn:
            migrate(conn)
        pool.close()
        with pytest.raises(RuntimeError, match="app.loader"), TestClient(create_app(settings)):
            pass
    finally:
        cleanup(settings)


def test_responses_are_cached_under_a_versioned_key(loaded_settings, redis_available):
    client = redis.Redis.from_url(loaded_settings.redis_url)
    prefix = loaded_settings.cache_prefix
    with TestClient(create_app(loaded_settings)) as c:
        c.get("/api/routes")
        version = int(client.get(f"{prefix}:dataset_version"))
        key = f"{prefix}:v{version}:routes"
        assert json.loads(client.get(key)) == c.get("/api/routes").json()
        # A hit really is served from Redis, not rebuilt from Postgres.
        client.set(key, b'["from-cache"]')
        assert c.get("/api/routes").json() == ["from-cache"]
        client.delete(key)
        assert len(c.get("/api/routes").json()) > 300  # rebuilt after eviction


def test_reload_removes_stale_cache_entries(base_settings, feeds_present, redis_available):
    settings = new_settings(base_settings, "stale")
    client = redis.Redis.from_url(settings.redis_url)
    try:
        loader.run(settings, DEFAULT_GTFS_DIR, ())
        with TestClient(create_app(settings)) as c:
            c.get("/api/routes")
        old = list(client.scan_iter(match=f"{settings.cache_prefix}:v*"))
        assert old
        report = loader.run(settings, DEFAULT_GTFS_DIR, ())
        assert report.stale_cache_keys_deleted == len(old)
        assert not list(client.scan_iter(match=f"{settings.cache_prefix}:v*"))
        assert int(client.get(f"{settings.cache_prefix}:dataset_version")) == report.version
    finally:
        cleanup(settings)


def test_api_works_when_redis_is_down(loaded_settings):
    down = loaded_settings.model_copy(update={"redis_url": "redis://127.0.0.1:1/0"})
    with TestClient(create_app(down)) as c:
        assert len(c.get("/api/routes").json()) > 300
        assert len(c.get("/api/subway/lines").json()["features"]) > 100
        assert c.get("/api/bus/routes/Q58/line").json()["features"]


def test_cells_and_route_lines_are_cached_and_made_up_cells_are_not(
    loaded_settings, redis_available
):
    client = redis.Redis.from_url(loaded_settings.redis_url)
    prefix = loaded_settings.cache_prefix
    with TestClient(create_app(loaded_settings)) as c:
        cells = c.get("/api/summary")  # warm the version key
        assert cells.status_code == 200
        version = int(client.get(f"{prefix}:dataset_version"))
        with psycopg.connect(
            loaded_settings.database_url, options=f"-c search_path={loaded_settings.db_schema}"
        ) as conn:
            cx, cy = conn.execute("SELECT cell_x, cell_y FROM bus_stop LIMIT 1").fetchone()
        first = c.get(f"/api/bus/stops/cells/{cx}/{cy}").json()
        key = f"{prefix}:v{version}:bus-cell:{cx}:{cy}"
        assert json.loads(client.get(key)) == first  # the cell is stored under its own key
        batch = c.get("/api/bus/stops/cells", params={"cells": f"{cx}:{cy},9000:9000"}).json()
        assert batch["cells"][f"{cx}:{cy}"] == first  # a batch reads the same entry
        c.get("/api/bus/routes/Q58/line")
        assert client.get(f"{prefix}:v{version}:bus-line:Q58")
        c.get("/api/bus/groups/Queens local/lines")
        assert client.get(f"{prefix}:v{version}:bus-group-lines:Queens local")
        before = set(client.scan_iter(match=f"{prefix}:v*"))
        for i in range(25):  # cells nobody has stops in must not create cache entries
            assert c.get(f"/api/bus/stops/cells/{9000 + i}/{9000 + i}").json()["features"] == []
        assert set(client.scan_iter(match=f"{prefix}:v*")) == before
        far = ",".join(f"{9100 + i}:{9100 + i}" for i in range(25))  # nor may a batch of them
        assert len(c.get("/api/bus/stops/cells", params={"cells": far}).json()["cells"]) == 25
        assert set(client.scan_iter(match=f"{prefix}:v*")) == before


def test_reload_clears_cells_and_lines_from_the_previous_version(
    base_settings, feeds_present, redis_available
):
    settings = new_settings(base_settings, "sweep")
    client = redis.Redis.from_url(settings.redis_url)
    try:
        bus_dirs = [d for d in DEFAULT_BUS_DIRS if (d / "stops.txt").is_file()]
        if not bus_dirs:
            pytest.skip("no bus feeds present")
        loader.run(settings, DEFAULT_GTFS_DIR, bus_dirs)
        with TestClient(create_app(settings)) as c:
            c.get("/api/bus/routes/Q58/line")
            c.get("/api/subway/lines")
        old = {k.decode() for k in client.scan_iter(match=f"{settings.cache_prefix}:v*")}
        assert any("bus-line:Q58" in k for k in old)
        report = loader.run(settings, DEFAULT_GTFS_DIR, bus_dirs)
        assert report.stale_cache_keys_deleted == len(old)
        assert not list(client.scan_iter(match=f"{settings.cache_prefix}:v*"))
    finally:
        cleanup(settings)
