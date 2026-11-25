"""Watches the commutes that are about to start, and messages their users when one is at risk:
`uv run python -m app.watch`.

Every `watch_interval_s` it looks at each active commute whose usual leave time is within the next
`lead_s` seconds (an hour by default), on one of its days. The commute is replayed against the
predicted trains (app/commutes.py), what to say is decided from what the user has already been told
that day (app/notify.py), and the message goes out by SMS. A commute outside that window is not
looked at: the predictions reach only so far ahead, and a message long before leaving would be
about trains that are not yet on the line.
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from datetime import time as clock_time
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import psycopg
import redis
from psycopg_pool import ConnectionPool

from . import commute_repo, commutes, notify
from .cache import make_client
from .db import make_pool
from .notify import Notifier
from .predictions import PredictionStore
from .realtime import TripPrediction
from .settings import Settings

log = logging.getLogger("app.watch")

NEW_YORK = ZoneInfo("America/New_York")


class Predictions(Protocol):
    def read_all(self) -> list[TripPrediction]: ...


@dataclass(frozen=True, slots=True)
class Outcome:
    """What one look at one commute came to."""

    commute_id: int
    status: str  # the verdict: ok, late, gap or unknown
    kind: str | None  # the message that was due: problem, worse, recovered, or None
    sent: bool
    error: str | None  # why the look or the sending failed, if it did


class Watcher:
    def __init__(
        self,
        pool: ConnectionPool,
        predictions: Predictions,
        notifier: Notifier,
        *,
        clock=time.time,
        tz: tzinfo = NEW_YORK,
        lead_s: int = 3600,
    ):
        self._pool = pool
        self._predictions = predictions
        self._notifier = notifier
        self._clock = clock
        self._tz = tz
        self._lead_s = lead_s

    def _epoch(self, day: date, hhmm: str) -> int:
        """When `hhmm` is on the wall clock of `day` in the commuter's time zone."""
        return int(
            datetime.combine(day, clock_time.fromisoformat(hhmm), tzinfo=self._tz).timestamp()
        )

    def run_once(self) -> list[Outcome]:
        now = self._clock()
        today = datetime.fromtimestamp(now, self._tz).date()
        with self._pool.connection() as conn:
            everything = commute_repo.active_commutes(conn)
        due = []
        for commute in everything:
            if today.isoweekday() not in commute["days"]:
                continue
            leave_at = self._epoch(today, commute["leave_time"])
            if leave_at - self._lead_s <= now <= leave_at:
                due.append((commute, leave_at))
        if not due:
            return []

        trips = self._predictions.read_all()
        outcomes = []
        for commute, leave_at in due:
            try:
                outcomes.append(self._look(commute, leave_at, today, trips))
            except Exception as e:  # one commute failing must not stop the others
                log.exception("Looking at commute %s failed", commute["id"])
                outcomes.append(Outcome(commute["id"], "unknown", None, False, _why(e)))
        return outcomes

    def _look(
        self, commute: dict[str, Any], leave_at: int, today: date, trips: list[TripPrediction]
    ) -> Outcome:
        spec = commutes.CommuteSpec(
            legs=tuple(_leg(leg) for leg in commute["legs"]),
            leave_at=leave_at,
            arrive_by=self._epoch(today, commute["arrive_by"]),
            start_walk_s=commute["start_walk_s"],
            end_walk_s=commute["end_walk_s"],
            margin_s=commute["margin_s"],
            gap_s=commute["gap_s"],
        )
        verdict = commutes.evaluate(spec, trips)
        commute_id = commute["id"]
        reached = notify.Decision(None, None)
        failed: Exception | None = None
        body = ""

        # One transaction per commute: an error rolls back this commute and no other. The state
        # is saved before the message goes, and kept only once it has gone, so a failed message
        # is tried again and a sent one is never forgotten.
        with self._pool.connection() as conn:
            previous = commute_repo.get_notify_state(conn, commute_id, today)
            reached = notify.decide(previous, verdict)
            if reached.kind is None:
                if reached.state is not None and reached.state != previous:
                    commute_repo.save_notify_state(conn, commute_id, today, reached.state)
                return Outcome(commute_id, verdict.status, None, False, None)

            phone = commute["phone"]
            if phone is None:
                return Outcome(commute_id, verdict.status, reached.kind, False, None)

            assert reached.state is not None
            commute_repo.save_notify_state(conn, commute_id, today, reached.state)
            leave_by = None
            if verdict.status == "late" and reached.kind in ("problem", "worse"):
                leave_by = commutes.suggest_leave_by(spec, trips)
            body = notify.format_message(commute["name"], verdict, reached.kind, leave_by, self._tz)
            commute_repo.log_notification(conn, commute_id, today, reached.kind, body, None)
            try:
                self._notifier.send(phone, body)
            except Exception as e:
                failed = e
                conn.rollback()

        if failed is not None:
            with self._pool.connection() as conn:
                commute_repo.log_notification(
                    conn, commute_id, today, reached.kind, body, _why(failed)
                )
            log.warning("Could not message about commute %s: %s", commute_id, _why(failed))
            return Outcome(commute_id, verdict.status, reached.kind, False, _why(failed))
        return Outcome(commute_id, verdict.status, reached.kind, True, None)


def _leg(leg: dict[str, Any]) -> commutes.Leg:
    if leg["kind"] == "walk":
        return commutes.Leg(kind="walk", walk_s=leg["walk_s"])
    return commutes.Leg(
        kind="ride",
        route_id=leg["route_id"],
        from_station=leg["from_station_id"],
        to_station=leg["to_station_id"],
        direction=leg["direction"],
    )


def _why(error: Exception) -> str:
    return str(error) or type(error).__name__


def main() -> None:
    parser = argparse.ArgumentParser(description="Message users whose commute is at risk.")
    parser.add_argument("--once", action="store_true", help="look one time and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    settings = Settings()
    client = make_client(settings.redis_url)
    if client is None:
        raise RuntimeError("REDIS_URL is not set, and the predicted trains are read from Redis")
    pool = make_pool(settings)
    watcher = Watcher(
        pool,
        PredictionStore(client, settings.cache_prefix, settings.live_ttl_s),
        notify.make_notifier(settings),
        lead_s=settings.watch_lead_s,
    )

    stop = threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
    log.info(
        "Watching commutes, %d minutes ahead, every %ds",
        settings.watch_lead_s // 60,
        settings.watch_interval_s,
    )
    try:
        while not stop.is_set():
            started = time.monotonic()
            try:
                outcomes = watcher.run_once()
            except (redis.RedisError, psycopg.Error) as e:
                log.error("Could not look at the commutes (%s); trying again", e)
            else:
                sent = sum(o.sent for o in outcomes)
                log.info("Looked at %d commutes, sent %d messages", len(outcomes), sent)
            if args.once:
                break
            stop.wait(max(0.0, settings.watch_interval_s - (time.monotonic() - started)))
    finally:
        pool.close()
        client.close()


if __name__ == "__main__":
    main()
