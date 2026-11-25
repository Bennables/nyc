"""Polls the MTA realtime feeds and publishes train and bus changes: `uv run python -m app.ingest`.

Every interval it fetches the eight subway feeds, works out where each train is, compares that
with what Redis already holds, and publishes only the difference (see app/live.py). It is the one
process that talks to the MTA, however many browsers are watching. With BUSTIME_API_KEY set it
also polls the live buses, which are stored and published a group at a time (see app/buses.py).

The static dataset must be loaded first (`python -m app.loader`), because positions are worked
out from the stations and line shapes in Postgres.
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import httpx
import redis

from . import buses, repo, trains
from .buses import BusNetwork
from .cache import make_client
from .db import make_pool
from .live import BUS_FEED, LiveKeys, LiveStore
from .predictions import PredictionStore
from .realtime import SUBWAY_FEEDS, parse_subway_feed, parse_vehicle_positions
from .segments import Polyline
from .settings import Settings

log = logging.getLogger("app.ingest")

BASE_URL = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/"
# Live buses are one feed for the whole city, and it needs an API key.
BUS_URL = "https://gtfsrt.prod.obanyc.com/vehiclePositions"

Fetch = Callable[[str], bytes]  # feed name -> the feed's bytes, raising on failure


@dataclass(slots=True)
class FeedReport:
    feed: str
    trains: int = 0
    changed: int = 0
    removed: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    rev: int | None = None
    error: str | None = None
    # What was published, kept so that `--log-stream` can print it.
    changed_records: list[trains.Record] = field(default_factory=list)
    removed_ids: list[str] = field(default_factory=list)


class Ingestor:
    def __init__(
        self,
        store: LiveStore,
        network: trains.Network,
        fetch: Fetch,
        feeds: Mapping[str, str] = SUBWAY_FEEDS,
        *,
        stale_after_s: float = 180,
        clock: Callable[[], float] = time.monotonic,
        predictions: PredictionStore | None = None,
    ):
        self._store = store
        self._predictions = predictions
        self._network = network
        self._fetch = fetch
        self._feeds = list(feeds)
        self._stale_after_s = stale_after_s
        self._clock = clock
        # A feed that has never worked counts as failing since the start, so trains left in Redis
        # by an earlier run are cleared if it never comes up.
        started = clock()
        self._last_ok = {feed: started for feed in self._feeds}

    def apply(self, feed: str, data: bytes) -> FeedReport:
        """Process one fetched feed: compare with what is stored and publish the difference."""
        report = FeedReport(feed)
        try:
            observations, predictions = parse_subway_feed(data)
        except ValueError as e:
            return self.failed(feed, str(e))
        previous = self._store.feed_records(feed)
        current, report.skipped = trains.build_feed(feed, observations, self._network, previous)
        changed, gone = trains.diff(previous, current)
        report.trains, report.changed, report.removed = len(current), len(changed), len(gone)
        report.changed_records, report.removed_ids = changed, gone
        report.rev = self._store.publish(feed, changed, gone)
        if self._predictions:
            self._predictions.replace(feed, predictions)
        self._last_ok[feed] = self._clock()
        return report

    def failed(self, feed: str, error: str) -> FeedReport:
        """Note that a feed could not be read. After a while its trains are taken off the map."""
        report = FeedReport(feed, error=error)
        if self._clock() - self._last_ok[feed] > self._stale_after_s:
            stale = list(self._store.feed_records(feed))
            if stale:
                report.removed = len(stale)
                report.removed_ids = stale
                report.rev = self._store.publish(feed, [], stale)
        return report

    def cycle(self, pool: ThreadPoolExecutor | None = None) -> list[FeedReport]:
        """Fetch every feed (at the same time when `pool` is given) and apply each one."""

        def get(feed: str) -> bytes | Exception:
            try:
                return self._fetch(feed)
            except Exception as e:  # one bad feed must not stop the others
                return e

        fetched = list(pool.map(get, self._feeds) if pool else map(get, self._feeds))
        return [
            self.failed(feed, f"{type(r).__name__}: {r}")
            if isinstance(r, Exception)
            else self.apply(feed, r)
            for feed, r in zip(self._feeds, fetched, strict=True)
        ]


class BusIngestor:
    """Like Ingestor, for the buses: one feed, stored and published in a group at a time."""

    def __init__(
        self,
        stores: Mapping[str, LiveStore],
        network: BusNetwork,
        fetch: Callable[[], bytes],
        *,
        stale_after_s: float = 180,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ):
        self._stores = dict(stores)  # group name -> that group's store
        self._network = network
        self._fetch = fetch
        self._stale_after_s = stale_after_s
        self._clock = clock
        self._wall_clock = wall_clock
        self._last_ok = clock()
        # Buses left out of the last poll, and why (an unknown route, or no report for too long).
        self.skipped: Counter[str] = Counter()

    @property
    def group_count(self) -> int:
        return len(self._stores)

    def _stored(self) -> dict[str, dict[str, trains.Record]]:
        return {g: s.feed_records(BUS_FEED) for g, s in self._stores.items()}

    def apply(self, data: bytes) -> list[FeedReport]:
        """Process one fetched feed: compare each group with what is stored and publish."""
        try:
            observations = parse_vehicle_positions(data)
        except ValueError as e:
            return self.failed(str(e))
        stored = self._stored()
        previous = {i: r for records in stored.values() for i, r in records.items()}
        current, self.skipped = buses.build_groups(
            observations, self._network, previous, self._wall_clock()
        )
        reports = []
        for group, store in self._stores.items():
            changed, gone = buses.diff(stored[group], current.get(group, {}))
            report = FeedReport(buses.group_slug(group), trains=len(current.get(group, {})))
            report.changed, report.removed = len(changed), len(gone)
            report.changed_records, report.removed_ids = changed, gone
            report.rev = store.publish(BUS_FEED, changed, gone)
            reports.append(report)
        self._last_ok = self._clock()
        return reports

    def failed(self, error: str) -> list[FeedReport]:
        """Note that the feed could not be read. After a while the buses come off the map."""
        stale_for = self._clock() - self._last_ok
        reports = []
        for group, store in self._stores.items():
            report = FeedReport(buses.group_slug(group), error=error)
            if stale_for > self._stale_after_s:
                stale = list(store.feed_records(BUS_FEED))
                if stale:
                    report.removed, report.removed_ids = len(stale), stale
                    report.rev = store.publish(BUS_FEED, [], stale)
            reports.append(report)
        return reports

    def cycle(self) -> list[FeedReport]:
        try:
            data = self._fetch()
        except Exception as e:  # a failed poll is retried next cycle
            return self.failed(f"{type(e).__name__}: {e}")
        return self.apply(data)


def load_bus_network(settings: Settings) -> BusNetwork:
    pool = make_pool(settings, max_size=1)
    try:
        with pool.connection() as conn:
            if repo.dataset_version(conn) is None:
                raise RuntimeError("No dataset in Postgres. Run: uv run python -m app.loader")
            lines, groups = repo.bus_geometry(conn)
    finally:
        pool.close()
    return BusNetwork({r: [Polyline(c) for c in cs] for r, cs in lines.items()}, groups)


def load_network(settings: Settings) -> trains.Network:
    pool = make_pool(settings, max_size=1)
    try:
        with pool.connection() as conn:
            if repo.dataset_version(conn) is None:
                raise RuntimeError("No dataset in Postgres. Run: uv run python -m app.loader")
            stations, lines = repo.subway_geometry(conn)
    finally:
        pool.close()
    return trains.Network(stations, {r: [Polyline(c) for c in cs] for r, cs in lines.items()})


def summarize(reports: list[FeedReport], seconds: float) -> str:
    ok = [r for r in reports if r.error is None]
    parts = [
        f"{len(ok)}/{len(reports)} feeds",
        f"{sum(r.trains for r in ok)} trains",
        f"{sum(r.changed for r in reports)} changed",
        f"{sum(r.removed for r in reports)} removed",
        f"{seconds:.1f}s",
    ]
    return ", ".join(parts)


def summarize_buses(reports: list[FeedReport], seconds: float) -> str:
    failed = [r for r in reports if r.error]
    if failed:
        return f"buses: feed failed ({failed[0].error})"
    return (
        f"buses: {sum(r.trains for r in reports)} in {len(reports)} groups, "
        f"{sum(r.changed for r in reports)} changed, {sum(r.removed for r in reports)} removed, "
        f"{seconds:.1f}s"
    )


def _clock(epoch_s: int) -> str:
    return time.strftime("%H:%M:%S", time.localtime(epoch_s))


def describe(record: trains.Record) -> str:
    """One line for a train or bus that was set: where it is going and when."""
    trip = record["id"].partition(":")[2]
    if record["id"].startswith("bus:"):
        moving = f"{len(record['path'])} points, heading {record['bearing']}"
        return f"+ {record['route']:<5} {trip}  {moving if len(record['path']) > 1 else 'standing'}"
    head = f"+ {record['route']:<3} {record['dir'] or '-'}  {trip}"
    if record["from"] == record["to"]:
        return f"{head}  at {record['to']}, not moving"
    return (
        f"{head}  {record['from']} -> {record['to']}"
        f"  leaves {_clock(record['t0'])}  arrives {_clock(record['t1'])}"
        f"  {len(record['path'])} points"
    )


def format_report(report: FeedReport) -> list[str]:
    """What one feed's poll put into Redis, as lines to print. Empty when nothing changed."""
    if not report.changed_records and not report.removed_ids:
        return []
    lines = [
        f"rev {report.rev}  feed {report.feed}: "
        f"{len(report.changed_records)} set, {len(report.removed_ids)} removed"
    ]
    lines += [f"  {describe(r)}" for r in report.changed_records]
    lines += [
        f"  - {train_id.partition(':')[2]}  (left the feed)" for train_id in report.removed_ids
    ]
    return lines


def run(
    settings: Settings,
    *,
    once: bool = False,
    interval_s: float | None = None,
    log_stream: bool = False,
    trains_only: bool = False,
) -> None:
    client = make_client(settings.redis_url)
    if client is None:
        raise RuntimeError("REDIS_URL is not set, and live trains are published through Redis")
    interval = interval_s if interval_s is not None else settings.live_poll_interval_s
    network = load_network(settings)
    store = LiveStore(client, LiveKeys.for_prefix(settings.cache_prefix), settings.live_ttl_s)
    # Buses are the bulk of the live data, so `trains_only` skips them even when a key is set.
    bus_key = None if trains_only else settings.bustime_api_key
    bus_network = load_bus_network(settings) if bus_key else None

    stop = threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())

    with (
        httpx.Client(
            base_url=BASE_URL,
            timeout=settings.live_fetch_timeout_s,
            headers={"User-Agent": "nyc-transit-ingest"},
        ) as http,
        httpx.Client(
            timeout=settings.live_fetch_timeout_s, headers={"User-Agent": "nyc-transit-ingest"}
        ) as bus_http,
        ThreadPoolExecutor(max_workers=len(SUBWAY_FEEDS)) as pool,
    ):

        def fetch(feed: str) -> bytes:
            response = http.get(SUBWAY_FEEDS[feed])
            response.raise_for_status()
            return response.content

        ingestor = Ingestor(
            store,
            network,
            fetch,
            stale_after_s=settings.live_stale_after_s,
            predictions=PredictionStore(client, settings.cache_prefix, settings.live_ttl_s),
        )
        bus_ingestor: BusIngestor | None = None
        if bus_network is not None and bus_key:
            key = bus_key

            def fetch_buses() -> bytes:
                try:
                    response = bus_http.get(BUS_URL, params={"key": key})
                    response.raise_for_status()
                except httpx.HTTPError as e:
                    # The key is in the address, and errors print the address.
                    raise RuntimeError(str(e).replace(key, "***")) from None
                return response.content

            bus_stores = {
                group: LiveStore(
                    client,
                    LiveKeys.for_bus_group(settings.cache_prefix, buses.group_slug(group)),
                    settings.live_ttl_s,
                )
                for group in sorted(set(bus_network.groups.values()))
            }
            bus_ingestor = BusIngestor(
                bus_stores, bus_network, fetch_buses, stale_after_s=settings.live_stale_after_s
            )
        log.info("Polling %d subway feeds every %gs", len(SUBWAY_FEEDS), interval)
        if bus_ingestor:
            log.info("Polling live buses too, in %d groups", bus_ingestor.group_count)
        elif trains_only:
            log.info("Trains only, so no live buses")
        else:
            log.info("No BUSTIME_API_KEY, so no live buses")
        while not stop.is_set():
            started = time.monotonic()
            try:
                reports = ingestor.cycle(pool)
                bus_started = time.monotonic()
                bus_reports = bus_ingestor.cycle() if bus_ingestor else []
            except redis.RedisError as e:
                log.error("Redis unavailable (%s); trying again next cycle", e)
            else:
                elapsed = time.monotonic() - started
                log.info(summarize(reports, elapsed))
                for r in reports:
                    if log_stream:
                        for line in format_report(r):
                            print(line, flush=True)
                    if r.error:
                        log.warning("Feed %s failed: %s", r.feed, r.error)
                    for why, n in r.skipped.items():
                        log.debug("Feed %s: skipped %d trains (%s)", r.feed, n, why)
                if bus_ingestor:
                    log.info(summarize_buses(bus_reports, time.monotonic() - bus_started))
                    for why, n in bus_ingestor.skipped.items():
                        log.debug("Buses: skipped %d (%s)", n, why)
                    if log_stream:
                        for r in bus_reports:
                            for line in format_report(r):
                                print(line, flush=True)
            if once:
                break
            stop.wait(max(0.0, interval - (time.monotonic() - started)))
    client.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Publish live subway train and bus positions to Redis."
    )
    parser.add_argument("--once", action="store_true", help="poll one time and exit")
    parser.add_argument("--interval", type=float, help="seconds between polls")
    parser.add_argument(
        "--log-stream",
        action="store_true",
        help="print every train put into Redis, and every one removed, on each poll",
    )
    parser.add_argument(
        "--trains-only",
        action="store_true",
        help="poll only the subway, even when BUSTIME_API_KEY is set (much less data to handle)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    run(
        Settings(),
        once=args.once,
        interval_s=args.interval,
        log_stream=args.log_stream,
        trains_only=args.trains_only,
    )


if __name__ == "__main__":
    main()
