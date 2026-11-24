"""Pushes the live trains to browsers as server-sent events.

One Redis subscription per API process feeds a `LiveHub`, which hands each message to every
browser connected to that process. A thousand browsers on one process cost one Redis connection.

Every browser connection is a stream of events:

    snapshot   {"rev", "now", "trains": [...]}                  every train, sent first
    update     {"rev", "now", "set": [...], "remove": [...]}    what changed since

`rev` is the revision from app/live.py. A connection that sees a revision out of sequence has
missed a message, so it sends a new snapshot instead of carrying on. The same happens after the
Redis subscription drops, or when a browser is too slow to keep up. `now` is the server's clock,
which the browser uses to place trains on their paths without trusting its own clock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable

import redis
import redis.asyncio as aredis

from .live import LiveKeys

log = logging.getLogger("uvicorn.error")

# A browser this far behind is sent a fresh snapshot instead of the messages it missed.
MAX_QUEUED = 64
HEARTBEAT_S = 15.0
RETRY_MS = 3000  # how long a browser waits before reconnecting, told to it in the stream


def sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


class Subscription:
    """One connected browser's inbox: messages from the channel, in order, as (rev, raw json).

    `None` in the inbox means "stop reading and take a new snapshot".
    """

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue(MAX_QUEUED)
        self.closed = False

    def push(self, message: tuple[int, str]) -> None:
        try:
            self.inbox.put_nowait(message)
        except asyncio.QueueFull:
            self.resync()

    def resync(self) -> None:
        while not self.inbox.empty():
            self.inbox.get_nowait()
        self.inbox.put_nowait(None)

    def close(self) -> None:
        self.closed = True
        self.resync()


class LiveHub:
    def __init__(self, client: aredis.Redis, keys: LiveKeys):
        self._client = client
        self._keys = keys
        self._subs: set[Subscription] = set()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._listen(), name="live-hub")

    async def stop(self) -> None:
        for sub in list(self._subs):
            sub.close()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._client.aclose()

    @property
    def watchers(self) -> int:
        return len(self._subs)

    async def _listen(self) -> None:
        """Relay the channel to every subscriber, for as long as the hub runs."""
        first = True
        while True:
            try:
                async with self._client.pubsub() as pubsub:
                    await pubsub.subscribe(self._keys.channel)
                    if not first:
                        # Whatever was published while the connection was down is lost.
                        for sub in self._subs:
                            sub.resync()
                    first = False
                    async for item in pubsub.listen():
                        if item["type"] != "message":
                            continue
                        raw = item["data"].decode()
                        message = (json.loads(raw)["rev"], raw)
                        for sub in list(self._subs):
                            sub.push(message)
            except (redis.RedisError, OSError) as e:
                log.warning("Live updates lost their Redis connection (%s); retrying", e)
                for sub in self._subs:
                    sub.resync()
                first = False
                await asyncio.sleep(1)

    async def snapshot(self) -> tuple[int, list[str]]:
        """The revision and every stored train (each as its JSON text), read together."""
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.get(self._keys.rev)
            for hash_key in self._keys.hashes.values():
                pipe.hgetall(hash_key)
            rev, *per_feed = await pipe.execute()
        return int(rev or 0), [v.decode() for trains in per_feed for v in trains.values()]

    async def events(
        self, *, heartbeat_s: float = HEARTBEAT_S, clock: Callable[[], float] = time.time
    ) -> AsyncIterator[str]:
        """The event stream for one browser. Ends when the browser disconnects."""
        sub = Subscription()
        # Subscribing before reading the snapshot means nothing published in between is lost.
        self._subs.add(sub)
        try:
            yield f"retry: {RETRY_MS}\n\n"
            while not sub.closed:
                rev, trains = await self.snapshot()
                yield sse(
                    "snapshot", f'{{"rev":{rev},"now":{clock():.3f},"trains":[{",".join(trains)}]}}'
                )
                last = rev
                has_trains = bool(trains)
                # Messages already waiting when the snapshot was read may be older than it.
                stale_allowance = sub.inbox.qsize()
                while True:
                    try:
                        message = await asyncio.wait_for(sub.inbox.get(), heartbeat_s)
                    except TimeoutError:
                        hashes = self._keys.hashes.values()
                        if has_trains and not await self._client.exists(*hashes):
                            # Every feed's trains expired without a message: the ingest worker
                            # is gone. Redis announces nothing when a key expires, so check on
                            # each idle beat, and let the browser take an (empty) snapshot.
                            break
                        yield ": keepalive\n\n"
                        continue
                    if message is None:
                        break
                    message_rev, raw = message
                    if stale_allowance > 0:
                        stale_allowance -= 1
                        if message_rev <= last:
                            continue
                    if message_rev != last + 1:
                        break  # one was missed, so start again from a snapshot
                    last = message_rev
                    has_trains = has_trains or '"set":[{' in raw
                    yield sse("update", f'{raw[:-1]},"now":{clock():.3f}}}')
        finally:
            self._subs.discard(sub)
