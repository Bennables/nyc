"""The live train state in Redis, and how changes to it are announced.

Redis holds two things under the cache prefix:

    {prefix}:live:trains     a hash, train id -> that train's record as JSON
    {prefix}:live:rev        a counter that goes up by one with every announced change
    {prefix}:live:updates    a pub/sub channel carrying each change

The hash is the truth. The channel only tells browsers that are already connected what just
changed. A browser that connects later reads the hash and is correct at once, and it never
replays anything. Redis pub/sub keeps no history, so a missed message is never recovered from the
channel. Instead every message carries its revision number: a reader that sees a number out of
sequence knows it missed one and reads the hash again.

Each change updates the hash, raises the counter and publishes, all in one Lua script, so a
reader that takes the counter and the hash together (`read_snapshot`) gets a matching pair.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import redis

Record = dict[str, Any]


@dataclass(frozen=True, slots=True)
class LiveKeys:
    trains: str
    rev: str
    channel: str

    @classmethod
    def for_prefix(cls, prefix: str) -> LiveKeys:
        return cls(
            trains=f"{prefix}:live:trains",
            rev=f"{prefix}:live:rev",
            channel=f"{prefix}:live:updates",
        )

    @classmethod
    def for_bus_group(cls, prefix: str, group_slug: str) -> LiveKeys:
        """The keys of one group of buses. Each group is stored and announced on its own, so a
        browser that shows one borough does not receive the buses of the others."""
        base = f"{prefix}:live:buses:{group_slug}"
        return cls(trains=base, rev=f"{base}:rev", channel=f"{base}:updates")


# KEYS: trains hash, revision counter, channel.
# ARGV: ttl, number of records to set, number of ids to remove, then each record as (id, json)
# and each removed id as (id, id as json). The message is built from the pieces the caller already
# encoded, so nothing is decoded and encoded again here.
_PUBLISH = """
local n_set = tonumber(ARGV[2])
local n_del = tonumber(ARGV[3])
local i = 4
local set = {}
for _ = 1, n_set do
  redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
  set[#set + 1] = ARGV[i + 1]
  i = i + 2
end
local gone = {}
for _ = 1, n_del do
  redis.call('HDEL', KEYS[1], ARGV[i])
  gone[#gone + 1] = ARGV[i + 1]
  i = i + 2
end
local rev = redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
redis.call('PUBLISH', KEYS[3],
  '{"rev":' .. rev .. ',"set":[' .. table.concat(set, ',') ..
  '],"remove":[' .. table.concat(gone, ',') .. ']}')
return rev
"""


def dump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"))


class LiveStore:
    """What the ingest worker uses: read the trains of one feed, and publish changes to them."""

    def __init__(self, client: redis.Redis, keys: LiveKeys, ttl_s: int):
        self._client = client
        self.keys = keys
        self._ttl_s = ttl_s
        self._publish = client.register_script(_PUBLISH)

    def feed_records(self, feed: str) -> dict[str, Record]:
        """The stored record of every train in `feed`."""
        wanted = f"{feed}:".encode()
        raw = self._client.hgetall(self.keys.trains)
        return {k.decode(): json.loads(v) for k, v in raw.items() if k.startswith(wanted)}

    def publish(self, changed: Sequence[Record], removed: Sequence[str]) -> int | None:
        """Store and announce a change. Returns its revision, or None when there was none.

        Every call that has nothing to say still keeps the stored trains from expiring, because
        the worker being alive and seeing no change is not the same as the worker being gone.
        """
        if not changed and not removed:
            self._client.expire(self.keys.trains, self._ttl_s)
            return None
        args: list[str | int] = [self._ttl_s, len(changed), len(removed)]
        for record in changed:
            args += [record["id"], dump(record)]
        for train_id in removed:
            args += [train_id, dump(train_id)]
        return int(
            self._publish(keys=[self.keys.trains, self.keys.rev, self.keys.channel], args=args)
        )


def decode_trains(raw: dict[bytes, bytes]) -> list[Record]:
    return [json.loads(v) for v in raw.values()]
