"""The predicted stop times of every subway trip, kept in Redis for the commute watcher.

The ingest worker replaces a feed's predictions on every poll. One hash holds each feed,
`{prefix}:live:predictions:{feed}`, from trip id to `{"route": ..., "stops": [[stop_id, arrival,
departure], ...]}` as JSON. Unlike the train records these are not published to browsers: the
watcher and the commute status read them on their own schedule.

A feed's hash is swapped for the new one in one transaction, so a reader sees the old trips or the
new ones and never a mixture, and a trip that has left the feed is gone. A feed that stops being
polled expires `ttl_s` after its last poll, so a dead worker does not leave predictions behind.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence

import redis

from .realtime import SUBWAY_FEEDS, StopPrediction, TripPrediction


class PredictionStore:
    def __init__(self, client: redis.Redis, prefix: str, ttl_s: int):
        self._client = client
        self._prefix = prefix
        self._ttl_s = ttl_s

    def _key(self, feed: str) -> str:
        return f"{self._prefix}:live:predictions:{feed}"

    def replace(self, feed: str, predictions: Sequence[TripPrediction]) -> None:
        """Make `predictions` everything that is stored for `feed`."""
        trips = {
            p.trip_id: json.dumps(
                {
                    "route": p.route_id,
                    "stops": [[s.stop_id, s.arrival, s.departure] for s in p.stops],
                },
                separators=(",", ":"),
            )
            for p in predictions
        }
        key = self._key(feed)
        with self._client.pipeline(transaction=True) as pipe:
            pipe.delete(key)
            if trips:
                pipe.hset(key, mapping=trips)
                pipe.expire(key, self._ttl_s)
            pipe.execute()

    def read(self, feed: str) -> list[TripPrediction]:
        return _decode(self._client.hgetall(self._key(feed)))

    def read_all(self, feeds: Iterable[str] = SUBWAY_FEEDS) -> list[TripPrediction]:
        """The predictions of every one of `feeds`, read in one round trip."""
        with self._client.pipeline(transaction=False) as pipe:
            for feed in feeds:
                pipe.hgetall(self._key(feed))
            return [p for raw in pipe.execute() for p in _decode(raw)]


def _decode(raw: dict[bytes, bytes]) -> list[TripPrediction]:
    out = []
    for trip_id, value in raw.items():
        data = json.loads(value)
        stops = tuple(StopPrediction(s[0], s[1], s[2]) for s in data["stops"])
        out.append(TripPrediction(trip_id.decode(), data["route"], stops))
    return out
