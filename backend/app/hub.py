"""Pushes the live trains to browsers as server-sent events.

One Redis subscription per API process, held by a `LiveListener`, carries the channel of every
stream (the subway, and each group of buses). It hands each message to that stream's `LiveHub`,
which passes it to every browser connected to that stream. A thousand browsers watching any
number of streams cost one Redis connection.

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
from collections.abc import AsyncIterator, Callable, Iterable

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
    """One stream (the subway, or one group of buses): the browsers watching it."""

    def __init__(self, client: aredis.Redis, keys: LiveKeys):
        self._client = client
        self._keys = keys
        self._subs: set[Subscription] = set()

    @property
    def channel(self) -> str:
        return self._keys.channel

    @property
    def watchers(self) -> int:
        return len(self._subs)

    def deliver(self, raw: str) -> None:
        """Hand one message from the channel to every browser watching."""
        try:
            message = (int(json.loads(raw)["rev"]), raw)
        except (ValueError, KeyError, TypeError):
            # A message that cannot be read is one the browsers cannot apply, so they start again.
            log.warning("Unreadable live message on %s; resyncing its browsers", self.channel)
            self.resync()
            return
        for sub in list(self._subs):
            sub.push(message)

    def resync(self) -> None:
        """Make every browser take a new snapshot, because a message may have been lost."""
        for sub in list(self._subs):
            sub.resync()

    def close(self) -> None:
        """End every open stream."""
        for sub in list(self._subs):
            sub.close()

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


class LiveListener:
    """The one Redis subscription of an API process, shared by every stream.

    Each hub has a channel of its own, so the listener subscribes to all of them together and
    routes each message to the hub whose channel it came on.
    """

    def __init__(self, client: aredis.Redis, hubs: Iterable[LiveHub]):
        self._client = client
        self._hubs = {hub.channel: hub for hub in hubs}
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._listen(), name="live-listener")

    async def stop(self) -> None:
        """End every open stream and stop listening. The client is the caller's to close."""
        for hub in self._hubs.values():
            hub.close()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _resync_all(self) -> None:
        for hub in self._hubs.values():
            hub.resync()

    async def _listen(self) -> None:
        """Relay every channel to its hub, for as long as the listener runs."""
        first = True
        while True:
            try:
                async with self._client.pubsub() as pubsub:
                    await pubsub.subscribe(*self._hubs)
                    if not first:
                        # Whatever was published while the connection was down is lost.
                        self._resync_all()
                    first = False
                    async for item in pubsub.listen():
                        if item["type"] != "message":
                            continue
                        if hub := self._hubs.get(item["channel"].decode()):
                            hub.deliver(item["data"].decode())
            except (redis.RedisError, OSError) as e:
                log.warning("Live updates lost their Redis connection (%s); retrying", e)
                self._resync_all()
                first = False
                await asyncio.sleep(1)
