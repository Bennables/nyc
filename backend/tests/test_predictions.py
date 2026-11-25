"""Predicted stop times (DESIGN.md 15.4): the parser, the Redis store and the ingest worker.

The parser tests need no services. The store and worker tests need a Redis and are skipped
without one. Every Redis test uses a key prefix of its own and deletes its keys afterwards.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import threading
import uuid

import pytest
import redis

from app import predictions as predictions_module
from app.ingest import Ingestor
from app.live import LiveKeys, LiveStore
from app.realtime import (
    SUBWAY_FEEDS,
    StopPrediction,
    TripPrediction,
    parse_feed,
    parse_trip_predictions,
)
from tests.live_helpers import small_network
from tests.prediction_helpers import Clock, Feeds, trip_feed

PredictionStore = predictions_module.PredictionStore

# ---- parse_trip_predictions -------------------------------------------------------------------


def by_trip(predictions: list[TripPrediction]) -> dict[str, TripPrediction]:
    """The order of trips is not part of the contract, so tests look them up by id."""
    assert len({p.trip_id for p in predictions}) == len(predictions)
    return {p.trip_id: p for p in predictions}


def test_a_trip_update_becomes_a_trip_prediction_with_its_stops_in_feed_order():
    data = trip_feed(
        [
            {
                "trip": "t1",
                "route": "A",
                "stops": [
                    ("H11S", 1_700_000_100, 1_700_000_130),
                    ("H12S", 1_700_000_200, 1_700_000_220),
                    ("H13S", 1_700_000_300, 1_700_000_330),
                ],
            }
        ]
    )
    assert parse_trip_predictions(data) == [
        TripPrediction(
            "t1",
            "A",
            (
                StopPrediction("H11S", 1_700_000_100, 1_700_000_130),
                StopPrediction("H12S", 1_700_000_200, 1_700_000_220),
                StopPrediction("H13S", 1_700_000_300, 1_700_000_330),
            ),
        )
    ]


def test_the_stops_stay_in_feed_order_even_when_the_times_or_ids_are_not_sorted():
    data = trip_feed(
        [{"trip": "t1", "stops": [("Z01N", 500, 510), ("A01N", 300, 310), ("M01N", 400, 410)]}]
    )
    (prediction,) = parse_trip_predictions(data)
    assert [s.stop_id for s in prediction.stops] == ["Z01N", "A01N", "M01N"]


def test_platform_ids_are_kept_exactly_as_given():
    data = trip_feed(
        [{"trip": "t1", "stops": [("H11S", 10, 20), ("A02N", 30, 40), ("101", 50, 60)]}]
    )
    (prediction,) = parse_trip_predictions(data)
    assert [s.stop_id for s in prediction.stops] == ["H11S", "A02N", "101"]


def test_a_trip_that_has_no_vehicle_is_included():
    data = trip_feed([{"trip": "t1", "stops": [("A02S", 1_030, 1_050)]}])
    assert parse_feed(data) == []  # not on the map, and yet:
    (prediction,) = parse_trip_predictions(data)
    assert prediction.trip_id == "t1"


def test_a_trip_that_has_a_vehicle_is_included_once():
    data = trip_feed(
        [{"trip": "t1", "stops": [("A02S", 1_030, 1_050)]}],
        [{"trip": "t1", "stop": "A02S", "status": "STOPPED_AT"}],
    )
    (prediction,) = parse_trip_predictions(data)
    assert prediction == TripPrediction("t1", "A", (StopPrediction("A02S", 1_030, 1_050),))


def test_a_trip_update_with_no_stop_time_updates_is_skipped():
    data = trip_feed(
        [
            {"trip": "empty", "stops": []},
            {"trip": "full", "stops": [("A02S", 1_030, 1_050)]},
        ]
    )
    assert list(by_trip(parse_trip_predictions(data))) == ["full"]


def test_a_feed_whose_only_trip_update_has_no_stops_gives_nothing():
    assert parse_trip_predictions(trip_feed([{"trip": "empty", "stops": []}])) == []


def test_both_times_given():
    (prediction,) = parse_trip_predictions(
        trip_feed([{"trip": "t1", "stops": [("A02S", 100, 130)]}])
    )
    assert prediction.stops == (StopPrediction("A02S", 100, 130),)


def test_only_an_arrival_given_leaves_the_departure_none():
    (prediction,) = parse_trip_predictions(
        trip_feed([{"trip": "t1", "stops": [("A02S", 100, None)]}])
    )
    assert prediction.stops == (StopPrediction("A02S", 100, None),)


def test_only_a_departure_given_leaves_the_arrival_none():
    (prediction,) = parse_trip_predictions(
        trip_feed([{"trip": "t1", "stops": [("A02S", None, 130)]}])
    )
    assert prediction.stops == (StopPrediction("A02S", None, 130),)


def test_a_stop_with_neither_time_is_kept_with_both_none():
    (prediction,) = parse_trip_predictions(
        trip_feed([{"trip": "t1", "stops": [("A02S", None, None), ("A03S", 200, None)]}])
    )
    assert prediction.stops == (
        StopPrediction("A02S", None, None),
        StopPrediction("A03S", 200, None),
    )


def test_a_zero_time_counts_as_no_time():
    data = trip_feed(
        [{"trip": "t1", "stops": [("A02S", 0, 130), ("A03S", 200, 0), ("A04S", 0, 0)]}]
    )
    (prediction,) = parse_trip_predictions(data)
    assert prediction.stops == (
        StopPrediction("A02S", None, 130),
        StopPrediction("A03S", 200, None),
        StopPrediction("A04S", None, None),
    )


def test_an_event_with_a_delay_and_no_time_counts_as_no_time():
    data = trip_feed([{"trip": "t1", "stops": [("A02S", {"delay": 60}, {"delay": 90})]}])
    (prediction,) = parse_trip_predictions(data)
    assert prediction.stops == (StopPrediction("A02S", None, None),)


def test_several_trips_on_several_routes_are_all_read():
    data = trip_feed(
        [
            {"trip": "a1", "route": "A", "stops": [("A02S", 100, 110)]},
            {"trip": "a2", "route": "A", "stops": [("A03S", 200, 210), ("A04S", 300, None)]},
            {"trip": "c1", "route": "C", "stops": [("A02N", 150, 160)]},
            {"trip": "e1", "route": "E", "stops": [("G05S", None, 400)]},
        ]
    )
    predictions = by_trip(parse_trip_predictions(data))
    assert set(predictions) == {"a1", "a2", "c1", "e1"}
    assert {t: p.route_id for t, p in predictions.items()} == {
        "a1": "A",
        "a2": "A",
        "c1": "C",
        "e1": "E",
    }
    assert predictions["a2"].stops == (
        StopPrediction("A03S", 200, 210),
        StopPrediction("A04S", 300, None),
    )
    assert predictions["c1"].stops == (StopPrediction("A02N", 150, 160),)
    assert predictions["e1"].stops == (StopPrediction("G05S", None, 400),)


def test_entities_that_are_vehicles_only_are_ignored():
    data = trip_feed(
        [{"trip": "t1", "stops": [("A02S", 100, 110)]}],
        [
            {"trip": "t1", "stop": "A02S", "status": "STOPPED_AT"},
            {"trip": "no_update", "stop": "A03S", "status": "IN_TRANSIT_TO"},
        ],
    )
    assert list(by_trip(parse_trip_predictions(data))) == ["t1"]


def test_a_feed_of_vehicles_only_gives_nothing():
    data = trip_feed(vehicles=[{"trip": "t1", "stop": "A02S", "status": "STOPPED_AT"}])
    assert parse_trip_predictions(data) == []


def test_a_feed_with_no_entities_gives_an_empty_list():
    assert parse_trip_predictions(trip_feed()) == []


def test_real_epoch_times_are_not_truncated():
    big = 4_000_000_000  # does not fit in 32 bits
    (prediction,) = parse_trip_predictions(
        trip_feed([{"trip": "t1", "stops": [("A02S", big, big + 30)]}])
    )
    assert prediction.stops == (StopPrediction("A02S", big, big + 30),)


@pytest.mark.parametrize(
    "garbage", [b"<html>503 Service Unavailable</html>", b"hello world", b"\xff\xff\xff", b"\x00"]
)
def test_bytes_that_are_not_a_feed_raise_value_error(garbage):
    with pytest.raises(ValueError):
        parse_trip_predictions(garbage)


def test_the_predictions_are_frozen_dataclasses_with_a_tuple_of_stops():
    (prediction,) = parse_trip_predictions(trip_feed([{"trip": "t1", "stops": [("A02S", 1, 2)]}]))
    assert dataclasses.is_dataclass(prediction) and dataclasses.is_dataclass(prediction.stops[0])
    assert isinstance(prediction.stops, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        prediction.route_id = "C"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        prediction.stops[0].arrival = 5  # type: ignore[misc]


def test_the_fields_are_named_and_ordered_as_the_spec_says():
    assert [f.name for f in dataclasses.fields(StopPrediction)] == [
        "stop_id",
        "arrival",
        "departure",
    ]
    assert [f.name for f in dataclasses.fields(TripPrediction)] == ["trip_id", "route_id", "stops"]
    a = TripPrediction("t1", "A", (StopPrediction("A02S", 1, None),))
    assert a == TripPrediction("t1", "A", (StopPrediction("A02S", 1, None),))
    assert a != TripPrediction("t1", "A", (StopPrediction("A02S", 1, 2),))


# ---- the store --------------------------------------------------------------------------------

TTL_S = 300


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
def store(client, prefix) -> PredictionStore:
    return PredictionStore(client, prefix, TTL_S)


def key(prefix: str, feed: str) -> str:
    return f"{prefix}:live:predictions:{feed}"


def trip(trip_id: str, route: str = "A", *stops: tuple) -> TripPrediction:
    stops = stops or (("A02S", 100, 110), ("A03S", 200, None))
    return TripPrediction(trip_id, route, tuple(StopPrediction(*s) for s in stops))


def read_by_trip(store: PredictionStore, feed: str) -> dict[str, TripPrediction]:
    return by_trip(store.read(feed))


def test_what_was_replaced_is_read_back(store):
    sent = [
        trip("t1", "A", ("A02S", 100, 110), ("A03S", 200, None), ("A04S", None, 300)),
        trip("t2", "C", ("A02N", 150, 160)),
    ]
    store.replace("ace", sent)
    assert read_by_trip(store, "ace") == {p.trip_id: p for p in sent}


def test_read_returns_trip_predictions_with_tuples_of_stop_predictions(store):
    store.replace("ace", [trip("t1")])
    (prediction,) = store.read("ace")
    assert isinstance(prediction, TripPrediction)
    assert isinstance(prediction.stops, tuple)
    assert all(isinstance(s, StopPrediction) for s in prediction.stops)


def test_the_stops_come_back_in_the_order_they_went_in(store):
    stops = [("Z01N", 500, 510), ("A01N", 300, 310), ("M01N", 400, None), ("B01N", None, None)]
    store.replace("ace", [trip("t1", "A", *stops)])
    (prediction,) = store.read("ace")
    assert [dataclasses.astuple(s) for s in prediction.stops] == stops


def test_replace_swaps_the_whole_hash_so_a_trip_that_left_the_feed_is_gone(store, client, prefix):
    store.replace("ace", [trip("t1"), trip("t2"), trip("t3")])
    store.replace("ace", [trip("t2"), trip("t4")])
    assert set(read_by_trip(store, "ace")) == {"t2", "t4"}
    assert set(client.hkeys(key(prefix, "ace"))) == {b"t2", b"t4"}


def test_replace_overwrites_a_trip_that_is_still_there_with_its_new_stops(store):
    store.replace("ace", [trip("t1", "A", ("A02S", 100, 110), ("A03S", 200, None))])
    store.replace("ace", [trip("t1", "A", ("A03S", 260, 270))])
    assert read_by_trip(store, "ace")["t1"].stops == (StopPrediction("A03S", 260, 270),)


def test_replacing_with_nothing_leaves_no_hash_and_reads_empty(store, client, prefix):
    store.replace("ace", [trip("t1"), trip("t2")])
    store.replace("ace", [])
    assert client.exists(key(prefix, "ace")) == 0
    assert store.read("ace") == []


def test_replacing_a_feed_that_was_never_written_with_nothing_is_fine(store, client, prefix):
    store.replace("ace", [])
    assert client.exists(key(prefix, "ace")) == 0
    assert store.read("ace") == []


def test_a_feed_that_was_never_written_reads_empty(store):
    assert store.read("l") == []
    assert store.read_all(["l", "g"]) == []


def test_the_expiry_is_ttl_s(client, prefix):
    store = PredictionStore(client, prefix, 120)
    store.replace("ace", [trip("t1")])
    assert 100 < client.ttl(key(prefix, "ace")) <= 120


def test_a_later_replace_refreshes_the_expiry(store, client, prefix):
    store.replace("ace", [trip("t1")])
    client.expire(key(prefix, "ace"), 5)
    store.replace("ace", [trip("t1")])  # the same trips: the worker is alive, so keep them
    assert 5 < client.ttl(key(prefix, "ace")) <= TTL_S


def test_a_replace_that_changes_the_trips_also_gets_a_fresh_expiry(store, client, prefix):
    store.replace("ace", [trip("t1")])
    client.expire(key(prefix, "ace"), 5)
    store.replace("ace", [trip("t2")])
    assert 5 < client.ttl(key(prefix, "ace")) <= TTL_S


def test_the_expiry_is_set_on_a_hash_that_had_none(store, client, prefix):
    client.hset(key(prefix, "ace"), "old", "{}")  # as if left without an expiry
    assert client.ttl(key(prefix, "ace")) == -1
    store.replace("ace", [trip("t1")])
    assert 0 < client.ttl(key(prefix, "ace")) <= TTL_S
    assert set(client.hkeys(key(prefix, "ace"))) == {b"t1"}


def test_the_stored_json_of_a_trip_has_a_route_and_stops_as_triples(store, client, prefix):
    store.replace(
        "ace", [trip("060700_A..S58R", "A", ("H11S", 1_000, 1_030), ("H12S", None, 1_100))]
    )
    assert client.hkeys(key(prefix, "ace")) == [b"060700_A..S58R"]
    raw = client.hget(key(prefix, "ace"), "060700_A..S58R")
    assert json.loads(raw) == {
        "route": "A",
        "stops": [["H11S", 1_000, 1_030], ["H12S", None, 1_100]],
    }


def test_a_stop_with_neither_time_is_stored_with_two_nulls(store, client, prefix):
    store.replace("ace", [trip("t1", "A", ("H11S", None, None))])
    assert json.loads(client.hget(key(prefix, "ace"), "t1"))["stops"] == [["H11S", None, None]]


def test_each_feed_has_its_own_key_under_the_prefix(store, client, prefix):
    store.replace("ace", [trip("t1")])
    store.replace("g", [trip("t2", "G")])
    assert sorted(client.keys(f"{prefix}:*")) == sorted(
        [key(prefix, "ace").encode(), key(prefix, "g").encode()]
    )
    assert client.hkeys(key(prefix, "g")) == [b"t2"]


def test_read_all_returns_the_trips_of_every_feed(store):
    store.replace("ace", [trip("t1"), trip("t2")])
    store.replace("g", [trip("t3", "G")])
    store.replace("l", [trip("t4", "L")])
    assert set(by_trip(store.read_all())) == {"t1", "t2", "t3", "t4"}


def test_read_all_defaults_to_the_subway_feeds(store, client, prefix):
    for feed in SUBWAY_FEEDS:
        store.replace(feed, [trip(f"trip_{feed}")])
    assert set(by_trip(store.read_all())) == {f"trip_{feed}" for feed in SUBWAY_FEEDS}
    assert inspect.signature(PredictionStore.read_all).parameters["feeds"].default is SUBWAY_FEEDS


def test_read_all_reads_the_feeds_it_is_given_and_no_others(store):
    store.replace("ace", [trip("t1")])
    store.replace("g", [trip("t2", "G")])
    store.replace("l", [trip("t3", "L")])
    assert set(by_trip(store.read_all(["ace", "l"]))) == {"t1", "t3"}
    assert set(by_trip(store.read_all(feeds=["g"]))) == {"t2"}
    assert set(by_trip(store.read_all({"g": "", "l": ""}))) == {"t2", "t3"}  # a mapping of feeds


def test_read_all_with_no_stored_trips_is_empty(store):
    assert store.read_all() == []


def test_read_all_keeps_each_trip_with_its_own_stops(store):
    store.replace("ace", [trip("t1", "A", ("A02S", 1, 2))])
    store.replace("g", [trip("t2", "G", ("G01N", 3, 4))])
    predictions = by_trip(store.read_all())
    assert predictions["t1"] == trip("t1", "A", ("A02S", 1, 2))
    assert predictions["t2"] == trip("t2", "G", ("G01N", 3, 4))


def test_replacing_one_feed_does_not_touch_another(store, client, prefix):
    store.replace("ace", [trip("t1")])
    store.replace("g", [trip("t2", "G")])
    client.expire(key(prefix, "g"), 50)
    store.replace("ace", [trip("t3")])
    assert set(read_by_trip(store, "g")) == {"t2"}
    assert client.ttl(key(prefix, "g")) <= 50  # not refreshed either
    store.replace("ace", [])
    assert set(read_by_trip(store, "g")) == {"t2"}


def test_the_same_trip_id_in_two_feeds_is_two_trips(store):
    store.replace("ace", [trip("t1", "A", ("A02S", 1, 2))])
    store.replace("g", [trip("t1", "G", ("G01N", 3, 4))])
    assert store.read("ace") == [trip("t1", "A", ("A02S", 1, 2))]
    assert store.read("g") == [trip("t1", "G", ("G01N", 3, 4))]
    assert len(store.read_all()) == 2


def test_stores_with_different_prefixes_do_not_see_each_other(client, prefix):
    one = PredictionStore(client, f"{prefix}:one", TTL_S)
    two = PredictionStore(client, f"{prefix}:two", TTL_S)
    one.replace("ace", [trip("t1")])
    assert two.read("ace") == []
    assert one.read("ace") == [trip("t1")]


def test_a_reader_never_sees_a_half_replaced_hash(client, prefix):
    """`replace` swaps the hash in one transaction, so a reader sees the old trips or the new
    ones and never an empty or mixed hash. Two sets of trips are swapped back and forth while a
    second thread reads the key as fast as it can. A replace done as delete-then-write in
    separate steps would show the reader an empty or partial hash (this can only catch that, not
    prove atomicity, so it is a probabilistic check that never fails for a correct store).
    """
    store = PredictionStore(client, prefix, TTL_S)
    size = 300
    sets = [[trip(f"{name}{i}") for i in range(size)] for name in ("a", "b")]
    expected = [{p.trip_id.encode() for p in s} for s in sets]
    store.replace("ace", sets[0])
    hash_key = key(prefix, "ace")
    stop = threading.Event()
    bad: list[set[bytes]] = []
    reads = 0

    def reader() -> None:
        nonlocal reads
        while not stop.is_set():
            seen = set(client.hkeys(hash_key))
            reads += 1
            if seen not in expected:
                bad.append(seen)
                return

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for i in range(150):
            store.replace("ace", sets[(i + 1) % 2])
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert reads > 0
    assert not bad, f"a reader saw {len(bad[0])} trips of {size}, which is neither set"


# ---- the worker -------------------------------------------------------------------------------

FEEDS = {"ace": "", "g": ""}


def standing(trip_id: str, stop: str = "A02S") -> dict:
    return {"trip": trip_id, "stop": stop, "status": "STOPPED_AT"}


def on_map(trip_id: str, stop: str = "A02S", route: str = "A") -> tuple[dict, dict]:
    """A train that is on the map: its vehicle and its trip update."""
    return (
        standing(trip_id, stop) | {"route": route, "ts": 990},
        {"trip": trip_id, "route": route, "stops": [(stop, 995, 1_005), ("A03S", 1_060, None)]},
    )


def waiting(trip_id: str, route: str = "A") -> dict:
    """A trip that has not left its first station: a trip update and no vehicle."""
    return {
        "trip": trip_id,
        "route": route,
        "stops": [("A01S", None, 1_100), ("A02S", 1_150, 1_160), ("A03S", 1_200, None)],
    }


@pytest.fixture
def live(client, prefix) -> LiveStore:
    return LiveStore(client, LiveKeys.for_prefix(prefix), TTL_S)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def feeds() -> Feeds:
    return Feeds()


@pytest.fixture
def ingestor(live, store, feeds, clock) -> Ingestor:
    return Ingestor(
        live, small_network(), feeds, FEEDS, stale_after_s=60, clock=clock, predictions=store
    )


def test_a_poll_stores_the_predictions_of_that_feed_including_trips_with_no_vehicle(
    ingestor, store, live, feeds
):
    vehicle, update = on_map("t1")
    feeds.data = {
        "ace": trip_feed([update, waiting("t2", "C")], [vehicle]),
        "g": trip_feed(),
    }
    ace, g = ingestor.cycle()
    assert ace.error is None and g.error is None
    assert set(live.feed_records("ace")) == {"ace:t1"}  # t2 is not on the map
    assert read_by_trip(store, "ace") == {
        "t1": trip("t1", "A", ("A02S", 995, 1_005), ("A03S", 1_060, None)),
        "t2": trip("t2", "C", ("A01S", None, 1_100), ("A02S", 1_150, 1_160), ("A03S", 1_200, None)),
    }
    assert store.read("g") == []


def test_each_feeds_predictions_are_stored_under_that_feed(ingestor, store, feeds):
    feeds.data = {
        "ace": trip_feed([waiting("t1")]),
        "g": trip_feed([waiting("t2", "G")]),
    }
    ingestor.cycle()
    assert set(read_by_trip(store, "ace")) == {"t1"}
    assert set(read_by_trip(store, "g")) == {"t2"}
    assert set(by_trip(store.read_all(FEEDS))) == {"t1", "t2"}


def test_the_next_poll_replaces_the_feeds_predictions(ingestor, store, feeds):
    feeds.data = {"ace": trip_feed([waiting("t1"), waiting("t2")]), "g": trip_feed()}
    ingestor.cycle()
    feeds.data["ace"] = trip_feed([waiting("t2"), waiting("t3")])
    ingestor.cycle()
    assert set(read_by_trip(store, "ace")) == {"t2", "t3"}


def test_a_trip_that_has_left_for_the_map_is_still_in_the_predictions(ingestor, store, live, feeds):
    feeds.data = {"ace": trip_feed([waiting("t1")]), "g": trip_feed()}
    ingestor.cycle()
    assert live.feed_records("ace") == {}
    vehicle, update = on_map("t1")
    feeds.data["ace"] = trip_feed([update], [vehicle])
    ingestor.cycle()
    assert set(live.feed_records("ace")) == {"ace:t1"}
    assert read_by_trip(store, "ace")["t1"].stops[0] == StopPrediction("A02S", 995, 1_005)


def test_a_feed_that_parses_with_no_trip_updates_clears_its_predictions(
    ingestor, store, client, prefix, feeds
):
    feeds.data = {"ace": trip_feed([waiting("t1")]), "g": trip_feed([waiting("t2", "G")])}
    ingestor.cycle()
    feeds.data["ace"] = trip_feed()
    ingestor.cycle()
    assert store.read("ace") == []
    assert client.exists(key(prefix, "ace")) == 0
    assert set(read_by_trip(store, "g")) == {"t2"}


def test_a_trip_update_with_no_stops_is_not_stored(ingestor, store, feeds):
    feeds.data = {
        "ace": trip_feed([{"trip": "empty", "stops": []}, waiting("t1")]),
        "g": trip_feed(),
    }
    ingestor.cycle()
    assert set(read_by_trip(store, "ace")) == {"t1"}


def test_a_train_left_off_the_map_for_an_unknown_stop_still_has_its_predictions(
    ingestor, store, live, feeds
):
    update = {"trip": "t1", "stops": [("H19N", 995, 1_005), ("H20N", 1_060, None)]}
    feeds.data = {"ace": trip_feed([update], [standing("t1", "H19N")]), "g": trip_feed()}
    ace, _ = ingestor.cycle()
    assert ace.trains == 0 and ace.skipped == {"unknown stop H19N": 1}
    assert live.feed_records("ace") == {}
    assert set(read_by_trip(store, "ace")) == {"t1"}


def test_every_successful_poll_refreshes_the_expiry_of_the_predictions(
    ingestor, store, client, prefix, feeds
):
    feeds.data = {"ace": trip_feed([waiting("t1")]), "g": trip_feed()}
    ingestor.cycle()
    client.expire(key(prefix, "ace"), 5)
    ingestor.cycle()  # the same feed again
    assert 5 < client.ttl(key(prefix, "ace")) <= TTL_S


def test_a_poll_whose_bytes_do_not_parse_leaves_the_stored_predictions_alone(
    ingestor, store, client, prefix, feeds
):
    feeds.data = {"ace": trip_feed([waiting("t1")]), "g": trip_feed([waiting("t2", "G")])}
    ingestor.cycle()
    before = read_by_trip(store, "ace")
    client.expire(key(prefix, "ace"), 50)
    feeds.data["ace"] = b"<html>503</html>"
    feeds.data["g"] = trip_feed([waiting("t3", "G")])
    ace, g = ingestor.cycle()
    assert ace.error and "not a GTFS-realtime feed" in ace.error and g.error is None
    assert read_by_trip(store, "ace") == before
    assert client.ttl(key(prefix, "ace")) <= 50  # not refreshed either
    assert set(read_by_trip(store, "g")) == {"t3"}  # the other feed carries on


def test_a_poll_that_fails_to_fetch_leaves_the_stored_predictions_alone(ingestor, store, feeds):
    feeds.data = {"ace": trip_feed([waiting("t1")]), "g": trip_feed()}
    ingestor.cycle()
    before = read_by_trip(store, "ace")
    feeds.data["ace"] = TimeoutError("timed out")
    ace, _ = ingestor.cycle()
    assert ace.error and "TimeoutError" in ace.error
    assert read_by_trip(store, "ace") == before


def test_predictions_stay_when_a_failing_feed_has_its_trains_taken_off_the_map(
    ingestor, store, live, feeds, clock
):
    vehicle, update = on_map("t1")
    feeds.data = {"ace": trip_feed([update, waiting("t2")], [vehicle]), "g": trip_feed()}
    ingestor.cycle()
    before = read_by_trip(store, "ace")
    feeds.data["ace"] = b"not a feed"
    clock.now += 61  # past stale_after_s
    ace, _ = ingestor.cycle()
    assert ace.removed == 1 and live.feed_records("ace") == {}
    assert read_by_trip(store, "ace") == before


def test_an_unparseable_first_poll_stores_no_predictions(ingestor, store, client, prefix, feeds):
    feeds.data = {"ace": b"<html>503</html>", "g": trip_feed()}
    ingestor.cycle()
    assert store.read("ace") == []
    assert client.keys(f"{prefix}:live:predictions:*") == []


def test_the_ingestor_has_no_predictions_store_by_default():
    assert inspect.signature(Ingestor).parameters["predictions"].default is None


def test_without_a_predictions_store_the_ingestor_works_as_before(
    live, client, prefix, feeds, clock
):
    ingestor = Ingestor(live, small_network(), feeds, FEEDS, stale_after_s=60, clock=clock)
    vehicle, update = on_map("t1")
    feeds.data = {"ace": trip_feed([update, waiting("t2")], [vehicle]), "g": trip_feed()}
    ace, g = ingestor.cycle()
    assert (ace.trains, ace.changed, ace.removed, ace.rev, ace.error) == (1, 1, 0, 1, None)
    assert g.error is None
    assert set(live.feed_records("ace")) == {"ace:t1"}
    assert client.keys(f"{prefix}:live:predictions:*") == []


# ---- the train stream is the same with and without predictions --------------------------------


def listen(client, live: LiveStore):
    pubsub = client.pubsub()
    pubsub.subscribe(live.keys.channel)
    assert pubsub.get_message(timeout=1)["type"] == "subscribe"
    return pubsub


def drain(pubsub) -> list[dict]:
    messages = []
    while m := pubsub.get_message(timeout=0.2):
        if m["type"] == "message":
            messages.append(json.loads(m["data"]))
    return messages


def summary(r) -> tuple:
    return (
        r.feed,
        r.trains,
        r.changed,
        r.removed,
        dict(r.skipped),
        r.rev,
        r.error,
        r.changed_records,
        r.removed_ids,
    )


def test_train_records_revisions_and_messages_are_identical_with_and_without_predictions(
    client, prefix
):
    """Two ingestors, each with a live store of its own, get the same polls. One of them also
    keeps predictions. Everything that reaches Redis for the trains must be the same."""
    plain_prefix, with_prefix = f"{prefix}:plain", f"{prefix}:with"
    plain_live = LiveStore(client, LiveKeys.for_prefix(plain_prefix), TTL_S)
    with_live = LiveStore(client, LiveKeys.for_prefix(with_prefix), TTL_S)
    predictions = PredictionStore(client, with_prefix, TTL_S)
    clocks = (Clock(), Clock())
    fetches = (Feeds(), Feeds())
    plain = Ingestor(
        plain_live, small_network(), fetches[0], FEEDS, stale_after_s=60, clock=clocks[0]
    )
    with_predictions = Ingestor(
        with_live,
        small_network(),
        fetches[1],
        FEEDS,
        stale_after_s=60,
        clock=clocks[1],
        predictions=predictions,
    )
    pubsubs = (listen(client, plain_live), listen(client, with_live))

    v1, u1 = on_map("t1")
    v2, u2 = on_map("t2", "A03S")
    moved = standing("t1", "A03S") | {"ts": 1_070, "seq": 11}
    moved_update = {"trip": "t1", "stops": [("A03S", 1_065, 1_080), ("A04S", 1_150, None)]}
    script = [
        # (feed data, seconds to advance the clock before the poll)
        ({"ace": trip_feed([u1, u2, waiting("w1")], [v1, v2]), "g": trip_feed([waiting("w2")])}, 0),
        ({"ace": trip_feed([u1, u2, waiting("w1")], [v1, v2]), "g": trip_feed([waiting("w2")])}, 5),
        ({"ace": trip_feed([moved_update, u2], [moved, v2]), "g": trip_feed()}, 5),
        ({"ace": b"<html>503</html>", "g": TimeoutError("down")}, 5),
        ({"ace": trip_feed([u2], [v2]), "g": trip_feed([waiting("w3")])}, 5),
        ({"ace": TimeoutError("down"), "g": b"garbage"}, 70),
        ({"ace": trip_feed([waiting("w4")]), "g": trip_feed()}, 5),
    ]
    for data, advance in script:
        for fetch, clock in zip(fetches, clocks, strict=True):
            clock.now += advance
            fetch.data = dict(data)
        reports = [plain.cycle(), with_predictions.cycle()]
        assert [summary(r) for r in reports[0]] == [summary(r) for r in reports[1]]
        assert {f: plain_live.feed_records(f) for f in FEEDS} == {
            f: with_live.feed_records(f) for f in FEEDS
        }
        assert client.get(plain_live.keys.rev) == client.get(with_live.keys.rev)
        assert drain(pubsubs[0]) == drain(pubsubs[1])

    # The run did publish things, so the comparison above was not between two empty streams.
    assert int(client.get(plain_live.keys.rev)) >= 4
    # And the predictions of the last poll are there.
    assert set(by_trip(predictions.read_all(FEEDS))) == {"w4"}
    assert client.keys(f"{plain_prefix}:live:predictions:*") == []
