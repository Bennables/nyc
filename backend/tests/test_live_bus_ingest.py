"""The bus worker: groups stored and announced one at a time. Needs a Redis, skipped without."""

from __future__ import annotations

import uuid

import pytest
import redis

from app.buses import group_slug
from app.ingest import BusIngestor
from app.live import LiveKeys, LiveStore
from tests.live_helpers import bus_feed_bytes, bus_network

GROUPS = ("Manhattan local", "Brooklyn local")


@pytest.fixture
def client(base_settings, redis_available):
    c = redis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
    yield c
    c.close()


@pytest.fixture
def prefix(client):
    p = f"nyc_test_{uuid.uuid4().hex[:8]}"
    yield p
    if leftover := client.keys(f"{p}:*"):
        client.delete(*leftover)


@pytest.fixture
def stores(client, prefix):
    return {
        g: LiveStore(client, LiveKeys.for_bus_group(prefix, group_slug(g)), 300) for g in GROUPS
    }


@pytest.fixture
def clock():
    now = [0.0]
    return now


@pytest.fixture
def ingestor(stores, clock):
    feed = [b""]
    ing = BusIngestor(
        stores,
        bus_network(),
        lambda: feed[0],
        stale_after_s=180,
        clock=lambda: clock[0],
        wall_clock=lambda: 1_000.0,
    )
    ing.feed = feed  # type: ignore[attr-defined]
    return ing


def bus(id: str, route: str = "M1", **kw) -> dict:
    return {"id": id, "route": route, "lon": -73.995, "lat": 40.70} | kw


def by_group(reports):
    return {r.feed: r for r in reports}


def test_each_group_has_its_own_keys_and_channel(prefix):
    a = LiveKeys.for_bus_group(prefix, "manhattan-local")
    b = LiveKeys.for_bus_group(prefix, "brooklyn-local")
    assert len({*a.hashes.values(), a.rev, a.channel, *b.hashes.values(), b.rev, b.channel}) == 6
    assert not set(LiveKeys.for_prefix(prefix).hashes.values()) & {
        *a.hashes.values(),
        *b.hashes.values(),
    }


def test_the_first_poll_publishes_each_bus_to_its_own_group(ingestor, stores):
    reports = by_group(ingestor.apply(bus_feed_bytes([bus("a"), bus("b", "B1"), bus("c", "B1")])))
    assert (reports["manhattan-local"].changed, reports["brooklyn-local"].changed) == (1, 2)
    assert set(stores["Manhattan local"].feed_records("bus")) == {"bus:a"}
    assert set(stores["Brooklyn local"].feed_records("bus")) == {"bus:b", "bus:c"}


def test_a_group_with_no_change_publishes_nothing_while_another_does(ingestor, stores):
    ingestor.apply(bus_feed_bytes([bus("a"), bus("b", "B1")]))
    reports = by_group(
        ingestor.apply(bus_feed_bytes([bus("a"), bus("b", "B1", ts=995, lon=-73.9945)]))
    )
    assert reports["manhattan-local"].rev is None
    assert reports["brooklyn-local"].rev == 2 and reports["brooklyn-local"].changed == 1


def test_a_bus_that_reports_again_moves_from_where_it_was(ingestor, stores):
    ingestor.apply(bus_feed_bytes([bus("a", ts=960, lon=-74.0)]))
    ingestor.apply(bus_feed_bytes([bus("a", ts=990, lon=-73.997)]))
    (rec,) = stores["Manhattan local"].feed_records("bus").values()
    assert (rec["t0"], rec["t1"]) == (960, 990)
    assert rec["path"][0] == [-74.0, 40.7] and rec["path"][-1] == [-73.997, 40.7]


def test_a_bus_that_leaves_the_feed_is_removed_and_the_others_stay(ingestor, stores):
    ingestor.apply(bus_feed_bytes([bus("a"), bus("b")]))
    reports = by_group(ingestor.apply(bus_feed_bytes([bus("a")])))
    assert reports["manhattan-local"].removed_ids == ["bus:b"]
    assert set(stores["Manhattan local"].feed_records("bus")) == {"bus:a"}


def test_a_feed_that_stays_down_has_its_buses_taken_off_the_map(ingestor, stores, clock):
    ingestor.apply(bus_feed_bytes([bus("a"), bus("b", "B1")]))
    clock[0] = 100
    assert all(r.removed == 0 for r in ingestor.failed("boom"))  # not for long enough yet
    clock[0] = 200
    assert sum(r.removed for r in ingestor.failed("boom")) == 2
    assert not stores["Manhattan local"].feed_records("bus")
    assert not stores["Brooklyn local"].feed_records("bus")


def test_something_that_is_not_a_feed_counts_as_a_failure(ingestor):
    reports = ingestor.apply(b"<html>503</html>")
    assert all(r.error and "not a GTFS-realtime feed" in r.error for r in reports)


def test_a_fetch_that_raises_is_a_failed_poll_not_a_crash(stores, clock):
    def boom() -> bytes:
        raise TimeoutError("slow")

    ing = BusIngestor(stores, bus_network(), boom, clock=lambda: clock[0])
    assert all(r.error == "TimeoutError: slow" for r in ing.cycle())


def test_unknown_routes_are_counted_and_left_out(ingestor, stores):
    ingestor.apply(bus_feed_bytes([bus("a"), bus("z", "ZZ")]))
    assert ingestor.skipped == {"unknown route": 1}
    assert set(stores["Manhattan local"].feed_records("bus")) == {"bus:a"}
