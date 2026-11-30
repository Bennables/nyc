"""Builders and fakes for the commute watcher tests (docs/DESIGN.md section 15.9).

Everything is synthetic: station and route ids are made up (the watcher does not check them
against the dataset), trips are `TripPrediction` objects, and times are built from local New York
wall clock times so that the tests read clearly and the DST cases are real.

The default commute leaves the door at `leave_at`, walks 300 s to the station, rides one train,
walks 300 s to the destination and wants to be there by `leave_at + 3600`, with 600 s of margin
and at most 600 s of waiting. `trips_for` builds the one train that gives a chosen slack and wait.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app import commute_repo, commutes, notify, watch
from app.notify import NotifyError
from app.realtime import StopPrediction, TripPrediction

NY = ZoneInfo("America/New_York")

ROUTE = "X1"
FROM_STATION = "S01"
TO_STATION = "S02"
DIRECTION = "N"

START_WALK_S = 300
END_WALK_S = 300
SPAN_S = 3600  # arrive_by minus leave_time of the default commute
MARGIN_S = 600
GAP_S = 600
NAME = "Morning to work"

ALL_DAYS = [1, 2, 3, 4, 5, 6, 7]
NOTIFIER_DOWN = "gateway is down"


def local(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    """Epoch seconds of a New York wall clock time (never an ambiguous or missing one)."""
    return int(datetime(year, month, day, hour, minute, second, tzinfo=NY).timestamp())


def local_date(epoch: float) -> date:
    return datetime.fromtimestamp(epoch, NY).date()


# ---- fakes -------------------------------------------------------------------------------------


class Clock:
    def __init__(self, now: float = 0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakePredictions:
    def __init__(self, trips: list[TripPrediction] = ()) -> None:
        self.trips = list(trips)

    def read_all(self) -> list[TripPrediction]:
        return list(self.trips)


class FakeNotifier:
    """Records every send. `fail_to` phones get a NotifyError, `crash_to` phones a RuntimeError."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []  # the sends that worked
        self.attempts: list[tuple[str, str]] = []  # every call, including the failed ones
        self.fail_all = False
        self.fail_to: set[str] = set()
        self.crash_to: set[str] = set()

    def send(self, to: str, body: str) -> None:
        self.attempts.append((to, body))
        if self.fail_all or to in self.fail_to:
            raise NotifyError(NOTIFIER_DOWN)
        if to in self.crash_to:
            raise RuntimeError("the notifier blew up")
        self.sent.append((to, body))

    def bodies_to(self, phone: str) -> list[str]:
        return [body for to, body in self.sent if to == phone]


# ---- trips and specs ---------------------------------------------------------------------------


def trip(
    trip_id: str,
    route_id: str,
    board: int,
    end: int,
    *,
    from_station: str = FROM_STATION,
    to_station: str = TO_STATION,
    direction: str = DIRECTION,
) -> TripPrediction:
    """A trip that departs `from_station` at `board` and reaches `to_station` at `end`."""
    return TripPrediction(
        trip_id=trip_id,
        route_id=route_id,
        stops=(
            StopPrediction(
                stop_id=f"{from_station}{direction}", arrival=board - 30, departure=board
            ),
            StopPrediction(stop_id=f"{to_station}{direction}", arrival=end, departure=end + 30),
        ),
    )


def trips_for(
    leave_at: int,
    *,
    slack_s: int,
    wait_s: int = 300,
    route_id: str = ROUTE,
    trip_id: str = "T1",
) -> list[TripPrediction]:
    """The single train that makes the default commute arrive `slack_s` before arrive-by and wait
    `wait_s` on the platform. Slack under 600 is late, a wait over 600 is a gap."""
    board = leave_at + START_WALK_S + wait_s
    end = leave_at + SPAN_S - slack_s - END_WALK_S
    assert end > board
    return [trip(trip_id, route_id, board, end)]


def ride_leg(
    route_id: str = ROUTE,
    from_station: str = FROM_STATION,
    to_station: str = TO_STATION,
    direction: str = DIRECTION,
) -> dict:
    return {
        "kind": "ride",
        "route_id": route_id,
        "from_station_id": from_station,
        "to_station_id": to_station,
        "direction": direction,
    }


def walk_leg(walk_s: int) -> dict:
    return {"kind": "walk", "walk_s": walk_s}


def commute_dict(**overrides) -> dict:
    base = {
        "name": NAME,
        "days": list(ALL_DAYS),
        "leave_time": "08:00",
        "arrive_by": "09:00",
        "start_walk_s": START_WALK_S,
        "end_walk_s": END_WALK_S,
        "margin_s": MARGIN_S,
        "gap_s": GAP_S,
        "active": True,
        "legs": [ride_leg()],
    }
    return base | overrides


def spec_for(
    leave_at: int,
    *,
    legs: list[commutes.Leg] | None = None,
    span_s: int = SPAN_S,
    start_walk_s: int = START_WALK_S,
    end_walk_s: int = END_WALK_S,
    margin_s: int = MARGIN_S,
    gap_s: int = GAP_S,
) -> commutes.CommuteSpec:
    if legs is None:
        legs = [
            commutes.Leg(
                kind="ride",
                route_id=ROUTE,
                from_station=FROM_STATION,
                to_station=TO_STATION,
                direction=DIRECTION,
            )
        ]
    return commutes.CommuteSpec(
        legs=tuple(legs),
        leave_at=leave_at,
        arrive_by=leave_at + span_s,
        start_walk_s=start_walk_s,
        end_walk_s=end_walk_s,
        margin_s=margin_s,
        gap_s=gap_s,
    )


def spec_ride(route_id: str, from_station: str, to_station: str, direction: str) -> commutes.Leg:
    return commutes.Leg(
        kind="ride",
        route_id=route_id,
        from_station=from_station,
        to_station=to_station,
        direction=direction,
    )


def spec_walk(walk_s: int) -> commutes.Leg:
    return commutes.Leg(kind="walk", walk_s=walk_s)


def expected_message(
    name: str, spec: commutes.CommuteSpec, trips: list[TripPrediction], kind: str
) -> str:
    """The text the watcher must send, built from the pure functions of sections 15.5 and 15.6."""
    verdict = commutes.evaluate(spec, trips)
    leave_by = None
    if kind in ("problem", "worse") and verdict.status == "late":
        leave_by = commutes.suggest_leave_by(spec, trips)
    return notify.format_message(name, verdict, kind, leave_by, NY)


def fields(outcome) -> tuple:
    return (outcome.commute_id, outcome.status, outcome.kind, outcome.sent, outcome.error)


def outcomes_for(outcomes: list, commute_id: int) -> list:
    return [o for o in outcomes if o.commute_id == commute_id]


def only_outcome(outcomes: list, commute_id: int):
    found = outcomes_for(outcomes, commute_id)
    assert len(found) == 1, f"expected one outcome for commute {commute_id}, got {found}"
    return found[0]


# ---- the database side -------------------------------------------------------------------------


@dataclass(frozen=True)
class User:
    id: int
    phone: str


# Ways a user can fail to be reachable. Each is repaired by `World.verify`.
PHONE_STATES = ("none", "unverified", "not_opted_in")


class World:
    """A pool on a schema with the commute tables, plus the fakes a Watcher is built from."""

    def __init__(self, pool) -> None:
        self.pool = pool
        self.predictions = FakePredictions()
        self.notifier = FakeNotifier()
        self.clock = Clock()
        self._users = 0

    # -- seeding

    def add_user(self, tag: str = "user", phone_state: str | None = None) -> User:
        """A user with a verified, opted-in phone, or one of the PHONE_STATES."""
        self._users += 1
        phone = f"+1555000{self._users:04d}"
        with self.pool.connection() as conn:
            user = commute_repo.upsert_user(conn, f"sub-{tag}-{self._users}", f"{tag}@example.com")
            if phone_state == "unverified":
                conn.execute(
                    "UPDATE app_user SET phone = %s, phone_verified_at = NULL, sms_opt_in = true "
                    "WHERE id = %s",
                    (phone, user["id"]),
                )
            elif phone_state is None or phone_state == "not_opted_in":
                commute_repo.set_verified_phone(conn, user["id"], phone)
                if phone_state == "not_opted_in":
                    conn.execute(
                        "UPDATE app_user SET sms_opt_in = false WHERE id = %s", (user["id"],)
                    )
            else:
                assert phone_state == "none", phone_state
        return User(user["id"], phone)

    def verify(self, user: User) -> None:
        with self.pool.connection() as conn:
            commute_repo.set_verified_phone(conn, user.id, user.phone)

    def add_commute(self, user: User, **overrides) -> int:
        with self.pool.connection() as conn:
            return commute_repo.create_commute(conn, user.id, commute_dict(**overrides))

    def refuse_state_for(self, commute_id: int) -> None:
        """Make the database refuse to save the state of this one commute (corrupt data on its
        row, in effect). A commute that is ok sends nothing, so saving its state is all it does."""
        with self.pool.connection() as conn:
            conn.execute(
                "CREATE OR REPLACE FUNCTION refuse_state() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'corrupt state row'; END $$"
            )
            conn.execute(
                f"CREATE TRIGGER refuse_state_{commute_id} BEFORE INSERT OR UPDATE ON notify_state "
                f"FOR EACH ROW WHEN (NEW.commute_id = {int(commute_id)}) "
                "EXECUTE FUNCTION refuse_state()"
            )

    # -- reading back

    def state_rows(self, commute_id: int) -> list[dict]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT service_date, status, sent_problem, sent_count, last_sent_slack_s "
                "FROM notify_state WHERE commute_id = %s ORDER BY service_date",
                (commute_id,),
            ).fetchall()

    def state(self, commute_id: int, service_date: date | None = None) -> dict | None:
        """The saved state of the commute (for one date, or the only one), as a plain dict."""
        rows = self.state_rows(commute_id)
        if service_date is not None:
            rows = [r for r in rows if r["service_date"] == service_date]
        assert len(rows) <= 1, rows
        if not rows:
            return None
        row = dict(rows[0])
        row.pop("service_date")
        return row

    def ok_looks(self, commute_id: int) -> int:
        """The ok looks in a row the database holds for the commute (its only date)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT ok_looks FROM notify_state WHERE commute_id = %s", (commute_id,)
            ).fetchone()
        assert row is not None
        return row["ok_looks"]

    def log(self, commute_id: int) -> list[dict]:
        with self.pool.connection() as conn:
            return commute_repo.notifications_for(conn, commute_id)

    def log_dates(self, commute_id: int) -> list[date]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT service_date FROM notification_log WHERE commute_id = %s ORDER BY id",
                (commute_id,),
            ).fetchall()
        return [r["service_date"] for r in rows]

    # -- running

    def watcher(self, **kwargs) -> watch.Watcher:
        return watch.Watcher(self.pool, self.predictions, self.notifier, clock=self.clock, **kwargs)

    def run(self, now: float, watcher: watch.Watcher | None = None) -> list:
        self.clock.now = now
        return (watcher or self.watcher()).run_once()
