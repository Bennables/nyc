"""Integration fixtures: real feeds loaded into a throwaway Postgres schema.

Everything runs against the project's Postgres/Redis but in an isolated schema and Redis key
prefix, dropped afterwards, so the suite never touches the real dataset. Tests that need the
infrastructure or the feeds are skipped when those are unavailable.
"""

from __future__ import annotations

import uuid

import psycopg
import pytest
import redis
from pydantic import ValidationError

from app import loader
from app.settings import DEFAULT_BUS_DIR, DEFAULT_GTFS_DIR, Settings


def _base_settings() -> Settings:
    try:
        s = Settings()
        with psycopg.connect(s.database_url, connect_timeout=3):
            pass
        return s
    except (ValidationError, psycopg.OperationalError) as e:
        pytest.skip(f"Postgres not available: {e}")


@pytest.fixture(scope="session")
def base_settings() -> Settings:
    return _base_settings()


@pytest.fixture(scope="session")
def feeds_present() -> bool:
    if not (DEFAULT_GTFS_DIR / "stops.txt").is_file():
        pytest.skip("gtfs_subway/ feed not present")
    return (DEFAULT_BUS_DIR / "stops.txt").is_file()


def new_settings(base: Settings, tag: str) -> Settings:
    uid = uuid.uuid4().hex[:8]
    return base.model_copy(
        update={"db_schema": f"test_{tag}_{uid}", "cache_prefix": f"nyc_test_{uid}"}
    )


def cleanup(settings: Settings) -> None:
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {settings.db_schema} CASCADE")
    if settings.redis_url:
        try:
            client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1)
            keys = list(client.scan_iter(match=f"{settings.cache_prefix}:*"))
            if keys:
                client.delete(*keys)
        except redis.RedisError:
            pass


@pytest.fixture(scope="session")
def loaded_settings(base_settings, feeds_present):
    """Settings pointing at a schema holding the full subway + bus dataset."""
    if not feeds_present:
        pytest.skip("gtfs_busco/ feed not present")
    settings = new_settings(base_settings, "full")
    loader.run(settings, DEFAULT_GTFS_DIR, DEFAULT_BUS_DIR)
    yield settings
    cleanup(settings)


@pytest.fixture(scope="session")
def redis_available(base_settings) -> bool:
    if not base_settings.redis_url:
        pytest.skip("REDIS_URL not configured")
    try:
        redis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1).ping()
    except redis.RedisError as e:
        pytest.skip(f"Redis not available: {e}")
    return True
