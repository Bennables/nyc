"""The live train state in Redis and the worker that feeds it. Needs a Redis, skipped without."""

from __future__ import annotations

import json
import time
import uuid

import pytest
import redis

from app.ingest import Ingestor
from app.live import LiveKeys, LiveStore
from tests.live_helpers import feed_bytes, small_network

TTL_S = 300


@pytest.fixture
def client(base_settings, redis_available):
    c = redis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
    yield c
    c.close()


@pytest.fixture
def store(client):
    prefix = f"nyc_test_{uuid.uuid4().hex[:8]}"
    keys = LiveKeys.for_prefix(prefix)
    yield LiveStore(client, keys, TTL_S)
    if leftover := client.keys(f"{prefix}:*"):
        client.delete(*leftover)


def rec(i: str, feed: str = "ace", **kw) -> dict:
    return {"id": f"{feed}:{i}", "feed": feed, "route": "A", "to": "A02", "t0": 1, "t1": 2} | kw


def listen(client, store):
    pubsub = client.pubsub()
    pubsub.subscribe(store.keys.channel)
    assert pubsub.get_message(timeout=1)["type"] == "subscribe"
    return pubsub


def next_message(pubsub) -> dict:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        m = pubsub.get_message(timeout=0.2)
        if m and m["type"] == "message":
            return json.loads(m["data"])
    raise AssertionError("no message arrived")


# ---- the store --------------------------------------------------------------------------------


def test_a_change_is_stored_and_announced_with_a_revision(client, store):
    pubsub = listen(client, store)
    rev = store.publish("ace", [rec("t1"), rec("t2")], [])
    assert rev == 1
    message = next_message(pubsub)
    assert message["rev"] == 1 and message["remove"] == []
    assert [r["id"] for r in message["set"]] == ["ace:t1", "ace:t2"]
    assert set(store.feed_records("ace")) == {"ace:t1", "ace:t2"}
    assert int(client.get(store.keys.rev)) == 1


def test_revisions_go_up_by_one_per_change(client, store):
    assert [store.publish("ace", [rec(f"t{i}")], []) for i in range(3)] == [1, 2, 3]


def test_removed_trains_leave_the_hash_and_are_named_in_the_message(client, store):
    store.publish("ace", [rec("t1"), rec("t2")], [])
    pubsub = listen(client, store)
    store.publish("ace", [], ["ace:t1"])
    message = next_message(pubsub)
    assert message["set"] == [] and message["remove"] == ["ace:t1"]
    assert set(store.feed_records("ace")) == {"ace:t2"}


def test_ids_that_need_escaping_survive(client, store):
    odd = 'ace:060700_A..S58R"\\'
    pubsub = listen(client, store)
    store.publish("ace", [rec(odd.removeprefix("ace:"))], [])
    store.publish("ace", [], [odd])
    assert next_message(pubsub)["set"][0]["id"] == odd
    assert next_message(pubsub)["remove"] == [odd]


def test_a_publish_with_nothing_to_say_changes_no_revision_and_sends_nothing(client, store):
    store.publish("ace", [rec("t1")], [])
    pubsub = listen(client, store)
    assert store.publish("ace", [], []) is None
    assert pubsub.get_message(timeout=0.3) is None
    assert int(client.get(store.keys.rev)) == 1


def test_stored_trains_expire_unless_the_worker_keeps_refreshing_them(client, store):
    store.publish("ace", [rec("t1")], [])
    assert 0 < client.ttl(store.keys.hash_of("ace")) <= TTL_S
    client.expire(store.keys.hash_of("ace"), 5)
    store.publish("ace", [], [])  # the worker is alive and sees no change
    assert client.ttl(store.keys.hash_of("ace")) > 5


def test_records_are_read_back_by_feed(client, store):
    store.publish("ace", [rec("t1", "ace"), rec("t3", "ace")], [])
    store.publish("g", [rec("t2", "g")], [])
    assert set(store.feed_records("ace")) == {"ace:t1", "ace:t3"}
    assert set(store.feed_records("g")) == {"g:t2"}
    assert store.feed_records("l") == {}


def test_each_feed_is_stored_under_a_key_of_its_own(client, store):
    store.publish("ace", [rec("t1", "ace")], [])
    store.publish("g", [rec("t2", "g")], [])
    assert client.hkeys(store.keys.hash_of("ace")) == [b"ace:t1"]
    assert client.hkeys(store.keys.hash_of("g")) == [b"g:t2"]
    assert client.hlen(store.keys.hash_of("l")) == 0


def test_feeds_share_one_sequence_of_revisions(client, store):
    assert store.publish("ace", [rec("t1", "ace")], []) == 1
    assert store.publish("g", [rec("t2", "g")], []) == 2
    assert store.publish("ace", [], ["ace:t1"]) == 3


def test_refreshing_one_feed_does_not_keep_another_alive(client, store):
    store.publish("ace", [rec("t1", "ace")], [])
    store.publish("g", [rec("t2", "g")], [])
    client.expire(store.keys.hash_of("ace"), 5)
    client.expire(store.keys.hash_of("g"), 5)
    store.publish("ace", [], [])
    assert client.ttl(store.keys.hash_of("ace")) > 5
    assert client.ttl(store.keys.hash_of("g")) <= 5


def test_a_feed_the_store_does_not_know_is_an_error(store):
    with pytest.raises(KeyError, match="nowhere"):
        store.publish("nowhere", [rec("t1", "nowhere")], [])
    with pytest.raises(KeyError, match="nowhere"):
        store.feed_records("nowhere")


# ---- the worker -------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class Feeds:
    """Stands in for the MTA: whatever is set here is what each feed fetch returns."""

    def __init__(self) -> None:
        self.data: dict[str, bytes | Exception] = {}

    def __call__(self, feed: str) -> bytes:
        result = self.data[feed]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def feeds() -> Feeds:
    return Feeds()


@pytest.fixture
def ingestor(store, feeds, clock) -> Ingestor:
    return Ingestor(
        store,
        small_network(),
        feeds,
        {"ace": "", "g": ""},
        stale_after_s=60,
        clock=clock,
    )


def standing(trip: str, stop: str = "A02S", **kw) -> dict:
    return {"trip": trip, "stop": stop, "status": "STOPPED_AT"} | kw


def with_next_stop(trip: str, *stops: tuple) -> dict:
    return {"trip": trip, "stops": list(stops)}


def one_train_feed(trip: str = "t1", stop: str = "A02S") -> bytes:
    return feed_bytes(
        vehicles=[standing(trip, stop, ts=990)],
        trip_updates=[with_next_stop(trip, (stop, 995, 1_005), ("A03S", 1_060, None))],
    )


def test_the_first_poll_publishes_every_train(ingestor, store, feeds):
    feeds.data = {"ace": one_train_feed("t1"), "g": one_train_feed("t2")}
    reports = ingestor.cycle()
    assert [(r.feed, r.trains, r.changed, r.removed) for r in reports] == [
        ("ace", 1, 1, 0),
        ("g", 1, 1, 0),
    ]
    record = store.feed_records("ace")["ace:t1"]
    assert (record["from"], record["to"], record["t0"], record["t1"]) == (
        "A02",
        "A03",
        1_005,
        1_060,
    )


def test_polling_the_same_trains_again_publishes_nothing(ingestor, store, feeds):
    feeds.data = {"ace": one_train_feed(), "g": one_train_feed("t2")}
    ingestor.cycle()
    reports = ingestor.cycle()
    assert [(r.changed, r.removed, r.rev) for r in reports] == [(0, 0, None), (0, 0, None)]


def test_a_train_that_leaves_the_feed_is_removed_and_the_others_stay(ingestor, store, feeds):
    feeds.data = {
        "ace": feed_bytes(
            vehicles=[standing("t1"), standing("t2", "A03S")],
            trip_updates=[with_next_stop("t1", ("A03S", 1_060, None))],
        ),
        "g": one_train_feed("t3"),
    }
    ingestor.cycle()
    feeds.data["ace"] = feed_bytes(vehicles=[standing("t2", "A03S")])
    reports = ingestor.cycle()
    assert reports[0].removed == 1
    assert set(store.feed_records("ace")) == {"ace:t2"}
    assert set(store.feed_records("g")) == {"g:t3"}


def test_a_train_that_moved_on_is_published_with_its_new_stretch(ingestor, store, feeds):
    feeds.data = {"ace": one_train_feed(stop="A02S"), "g": feed_bytes()}
    ingestor.cycle()
    feeds.data["ace"] = feed_bytes(
        vehicles=[standing("t1", "A03S", ts=1_070, seq=11)],
        trip_updates=[with_next_stop("t1", ("A03S", 1_065, 1_080), ("A04S", 1_150, None))],
    )
    (ace, _) = ingestor.cycle()
    assert ace.changed == 1
    assert store.feed_records("ace")["ace:t1"]["to"] == "A04"


def test_a_failing_feed_keeps_its_trains_for_a_while_and_loses_the_rest_of_the_cycle_nothing(
    ingestor, store, feeds, clock
):
    feeds.data = {"ace": one_train_feed(), "g": one_train_feed("t2")}
    ingestor.cycle()
    feeds.data["ace"] = TimeoutError("timed out")
    clock.now += 30
    ace, g = ingestor.cycle()
    assert ace.error and "TimeoutError" in ace.error and ace.removed == 0
    assert g.error is None
    assert set(store.feed_records("ace")) == {"ace:t1"}


def test_a_feed_that_stays_down_has_its_trains_taken_off_the_map(ingestor, store, feeds, clock):
    feeds.data = {"ace": one_train_feed(), "g": one_train_feed("t2")}
    ingestor.cycle()
    feeds.data["ace"] = TimeoutError("timed out")
    clock.now += 61
    ace, _ = ingestor.cycle()
    assert ace.removed == 1
    assert store.feed_records("ace") == {}
    assert set(store.feed_records("g")) == {"g:t2"}


def test_a_feed_that_comes_back_is_published_again(ingestor, store, feeds, clock):
    feeds.data = {"ace": one_train_feed(), "g": feed_bytes()}
    ingestor.cycle()
    feeds.data["ace"] = TimeoutError("down")
    clock.now += 61
    ingestor.cycle()
    feeds.data["ace"] = one_train_feed()
    ace, _ = ingestor.cycle()
    assert ace.changed == 1 and set(store.feed_records("ace")) == {"ace:t1"}


def test_something_that_is_not_a_feed_counts_as_a_failure(ingestor, feeds):
    feeds.data = {"ace": b"<html>503</html>", "g": feed_bytes()}
    ace, g = ingestor.cycle()
    assert ace.error and "not a GTFS-realtime feed" in ace.error
    assert g.error is None


def test_trains_at_unknown_stops_are_counted_and_left_out(ingestor, store, feeds):
    feeds.data = {"ace": feed_bytes(vehicles=[standing("t1", "H19N")]), "g": feed_bytes()}
    ace, _ = ingestor.cycle()
    assert ace.trains == 0 and ace.skipped == {"unknown stop H19N": 1}
