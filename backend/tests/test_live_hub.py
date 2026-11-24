"""The browser-facing event stream: snapshots, updates, missed messages. Needs a Redis."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
import redis
import redis.asyncio as aredis

from app import hub as hub_module
from app.hub import LiveHub
from app.live import LiveKeys, LiveStore

TIMEOUT_S = 3.0


@pytest.fixture
def keys(base_settings, redis_available):
    keys = LiveKeys.for_prefix(f"nyc_test_{uuid.uuid4().hex[:8]}")
    yield keys
    sync = redis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
    if leftover := [*sync.keys(f"{keys.rev.rsplit(':', 1)[0]}:*")]:
        sync.delete(*leftover)
    sync.close()


@pytest.fixture
def store(base_settings, keys):
    client = redis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
    yield LiveStore(client, keys, 300)
    client.close()


def rec(i: str, **kw) -> dict:
    return {"id": f"ace:{i}", "feed": "ace", "route": "A", "from": "A01", "to": "A02"} | kw


def run_hub(base_settings, keys, scenario):
    """Run `scenario(hub)` with a started hub whose Redis subscription is ready."""

    async def main():
        client = aredis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
        hub = LiveHub(client, keys)
        await hub.start()
        try:
            for _ in range(100):  # wait for the subscription to exist
                if (await client.pubsub_numsub(keys.channel))[0][1] >= 1:
                    break
                await asyncio.sleep(0.02)
            return await asyncio.wait_for(scenario(hub), TIMEOUT_S * 4)
        finally:
            await hub.stop()

    return asyncio.run(main())


async def next_event(stream) -> tuple[str, dict]:
    """The next real event, skipping the retry line and keepalive comments."""
    while True:
        chunk = await asyncio.wait_for(stream.__anext__(), TIMEOUT_S)
        if chunk.startswith("event:"):
            head, data = chunk.strip().split("\n", 1)
            return head.removeprefix("event: "), json.loads(data.removeprefix("data: "))


def test_a_new_connection_starts_with_every_train_and_never_a_replay(base_settings, keys, store):
    store.publish("ace", [rec("t1"), rec("t2")], [])
    store.publish("ace", [], ["ace:t1"])  # history that must not be replayed

    async def scenario(hub):
        stream = hub.events()
        event, data = await next_event(stream)
        assert event == "snapshot"
        assert [t["id"] for t in data["trains"]] == ["ace:t2"]
        assert data["rev"] == 2 and data["now"] > 0
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_an_empty_map_is_a_valid_snapshot(base_settings, keys):
    async def scenario(hub):
        stream = hub.events()
        event, data = await next_event(stream)
        assert event == "snapshot" and data["trains"] == [] and data["rev"] == 0
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_changes_after_the_snapshot_arrive_in_order(base_settings, keys, store):
    store.publish("ace", [rec("t1")], [])

    async def scenario(hub):
        stream = hub.events()
        await next_event(stream)
        await asyncio.to_thread(store.publish, "ace", [rec("t2")], [])
        await asyncio.to_thread(store.publish, "ace", [rec("t1", to="A03")], ["ace:t2"])
        e1, d1 = await next_event(stream)
        e2, d2 = await next_event(stream)
        assert (e1, d1["rev"], [t["id"] for t in d1["set"]]) == ("update", 2, ["ace:t2"])
        assert (e2, d2["rev"], d2["set"][0]["to"], d2["remove"]) == ("update", 3, "A03", ["ace:t2"])
        assert d1["now"] > 0
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_every_connection_gets_every_change_from_one_subscription(base_settings, keys, store):
    async def scenario(hub):
        streams = [hub.events() for _ in range(3)]
        for s in streams:
            await next_event(s)
        assert hub.watchers == 3
        await asyncio.to_thread(store.publish, "ace", [rec("t1")], [])
        for s in streams:
            _, data = await next_event(s)
            assert [t["id"] for t in data["set"]] == ["ace:t1"]
        for s in streams:
            await s.aclose()
        assert hub.watchers == 0  # closed connections are forgotten

    run_hub(base_settings, keys, scenario)


def test_a_missed_message_means_a_new_snapshot_not_a_wrong_map(base_settings, keys, store):
    store.publish("ace", [rec("t1")], [])

    async def scenario(hub):
        stream = hub.events()
        await next_event(stream)
        (sub,) = hub._subs
        # Revision 2 never reaches this browser (it is detached while it goes by), and 3 does.
        hub._subs.discard(sub)
        await asyncio.to_thread(store.publish, "ace", [rec("t2")], [])
        await asyncio.sleep(0.2)
        hub._subs.add(sub)
        await asyncio.to_thread(store.publish, "ace", [rec("t3")], [])
        event, data = await next_event(stream)
        assert event == "snapshot" and data["rev"] == 3
        assert sorted(t["id"] for t in data["trains"]) == ["ace:t1", "ace:t2", "ace:t3"]
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_a_message_older_than_the_snapshot_is_skipped(base_settings, keys, store):
    store.publish("ace", [rec("t1")], [])
    store.publish("ace", [rec("t2")], [])  # revision 2, already in the snapshot

    async def scenario(hub):
        stream = hub.events()
        await stream.__anext__()  # the retry line: subscribed, snapshot not read yet
        (sub,) = hub._subs
        sub.push((2, '{"rev":2,"set":[],"remove":[]}'))  # arrives before the snapshot is read
        event, data = await next_event(stream)
        assert (event, data["rev"]) == ("snapshot", 2)
        await asyncio.to_thread(store.publish, "ace", [rec("t3")], [])
        event, data = await next_event(stream)
        assert (event, data["rev"]) == ("update", 3)  # not a second snapshot
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_a_browser_that_falls_far_behind_is_resynced_instead_of_buffered(
    base_settings, keys, store
):
    async def scenario(hub):
        stream = hub.events()
        await next_event(stream)
        (sub,) = hub._subs
        for i in range(hub_module.MAX_QUEUED + 1):
            sub.push((i + 1, "{}"))
        assert sub.inbox.qsize() == 1  # the queue was emptied, leaving only the resync marker
        await asyncio.to_thread(store.publish, "ace", [rec("t1")], [])
        event, data = await next_event(stream)
        assert event == "snapshot" and [t["id"] for t in data["trains"]] == ["ace:t1"]
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_an_idle_connection_is_kept_alive(base_settings, keys):
    async def scenario(hub):
        stream = hub.events(heartbeat_s=0.05)
        await next_event(stream)
        chunk = await asyncio.wait_for(stream.__anext__(), TIMEOUT_S)
        assert chunk == ": keepalive\n\n"
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_the_snapshot_holds_the_trains_of_every_feed(base_settings, keys, store):
    store.publish("ace", [rec("t1")], [])
    store.publish("g", [rec("t2", feed="g", id="g:t2")], [])

    async def scenario(hub):
        stream = hub.events()
        _, data = await next_event(stream)
        await stream.aclose()
        return data

    data = run_hub(base_settings, keys, scenario)
    assert data["rev"] == 2
    assert sorted(t["id"] for t in data["trains"]) == ["ace:t1", "g:t2"]


def test_trains_that_expire_with_the_worker_gone_are_cleared_from_the_browser(
    base_settings, keys, store
):
    store.publish("ace", [rec("t1")], [])

    async def scenario(hub):
        stream = hub.events(heartbeat_s=0.05)
        _, data = await next_event(stream)
        assert len(data["trains"]) == 1
        # What Redis does when the worker has stopped refreshing the hash: expire it, silently.
        await hub._client.delete(*keys.hashes.values())
        event, data = await next_event(stream)
        assert event == "snapshot" and data["trains"] == []
        await stream.aclose()

    run_hub(base_settings, keys, scenario)


def test_stopping_the_hub_ends_every_open_stream(base_settings, keys):
    async def main():
        client = aredis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
        hub = LiveHub(client, keys)
        await hub.start()
        stream = hub.events()
        await next_event(stream)
        await hub.stop()
        with pytest.raises(StopAsyncIteration):
            while True:
                await asyncio.wait_for(stream.__anext__(), TIMEOUT_S)

    asyncio.run(main())


def test_the_endpoint_says_so_when_redis_is_not_configured(loaded_settings):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(loaded_settings.model_copy(update={"redis_url": None}))) as client:
        response = client.get("/api/live/trains")
    assert response.status_code == 503
    assert "Redis" in response.json()["detail"]


def test_a_bus_group_stream_carries_only_that_groups_buses(base_settings, redis_available):
    prefix = f"nyc_test_{uuid.uuid4().hex[:8]}"
    brooklyn = LiveKeys.for_bus_group(prefix, "brooklyn-local")
    manhattan = LiveKeys.for_bus_group(prefix, "manhattan-local")
    client = redis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
    try:
        LiveStore(client, brooklyn, 300).publish("bus", [rec("b1", id="bus:b1")], [])
        LiveStore(client, manhattan, 300).publish("bus", [rec("m1", id="bus:m1")], [])

        async def scenario(hub):
            stream = hub.events()
            _, data = await next_event(stream)
            await stream.aclose()
            return [t["id"] for t in data["trains"]]

        assert run_hub(base_settings, brooklyn, scenario) == ["bus:b1"]
        assert run_hub(base_settings, manhattan, scenario) == ["bus:m1"]
    finally:
        client.delete(*client.keys(f"{prefix}:*"))
        client.close()


def test_the_bus_endpoint_says_so_when_redis_is_not_configured(loaded_settings):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(loaded_settings.model_copy(update={"redis_url": None}))) as client:
        response = client.get("/api/live/buses/Brooklyn%20local")
    assert response.status_code == 503
    assert "Redis" in response.json()["detail"]


def test_an_unknown_bus_group_is_not_found(loaded_settings, redis_available):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(loaded_settings)) as client:
        response = client.get("/api/live/buses/Nowhere")
    assert response.status_code == 404
