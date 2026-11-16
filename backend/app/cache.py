"""Redis response cache with versioned keys.

Every cached body lives under `{prefix}:v{version}:{name}` and never expires. The loader bumps the
dataset version after a successful load, which orphans the old entries at once, and deletes them.
If Redis is unreachable the API still works: it just builds each response from Postgres.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import redis

log = logging.getLogger("uvicorn.error")

_TIMEOUT_S = 0.5  # a dead cache must never make requests hang


def make_client(url: str | None) -> redis.Redis | None:
    if not url:
        return None
    return redis.Redis.from_url(url, socket_connect_timeout=_TIMEOUT_S, socket_timeout=_TIMEOUT_S)


def version_key(prefix: str) -> str:
    return f"{prefix}:dataset_version"


def publish_version(client: redis.Redis, prefix: str, version: int) -> int:
    """Point the cache at a new dataset version and drop entries from older ones.

    Returns how many stale keys were deleted.
    """
    client.set(version_key(prefix), version)
    keep = f"{prefix}:v{version}:"
    stale = [
        k
        for k in client.scan_iter(match=f"{prefix}:v*", count=500)
        if not k.decode().startswith(keep)
    ]
    return client.delete(*stale) if stale else 0


class ResponseCache:
    def __init__(self, client: redis.Redis | None, prefix: str, db_version: Callable[[], int]):
        self._client = client
        self._prefix = prefix
        self._db_version = db_version

    def _version(self) -> int | None:
        """The current dataset version, or None when Redis can't be used."""
        assert self._client is not None
        raw = self._client.get(version_key(self._prefix))
        if raw is not None:
            return int(raw)
        version = self._db_version()
        self._client.set(version_key(self._prefix), version, nx=True)
        return version

    def get_or_build(self, name: str, build: Callable[[], bytes]) -> bytes:
        if self._client is None:
            return build()
        try:
            version = self._version()
            key = f"{self._prefix}:v{version}:{name}"
            hit = self._client.get(key)
            if hit is not None:
                return hit
        except redis.RedisError as e:
            log.warning("Redis unavailable (%s); serving %s uncached", e, name)
            return build()
        body = build()
        try:
            self._client.set(key, body)
        except redis.RedisError as e:
            log.warning("Could not cache %s: %s", name, e)
        return body
