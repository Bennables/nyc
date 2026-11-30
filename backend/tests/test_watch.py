"""The commute watcher (docs/DESIGN.md section 15.9): when a commute is looked at, what is sent to
whom, and what is saved.

The watcher is driven with a fake predictions source, a fake notifier and an injected clock. The
database is real: a throwaway schema holding only the migrated tables (the watcher does not read
the GTFS dataset), and every test starts with no users. Clock values come from New York wall
clock times, so the DST days are real.

Tuesday 2026-03-03 is the ordinary day. Sunday 2026-03-08 springs forward and Sunday 2026-11-01
falls back, and the commute leaves at 08:00 local on all of them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest

from app import watch
from app.db import make_pool, migrate
from app.notify import RECOVERY_LOOKS

from .conftest import cleanup, new_settings
from .watch_helpers import (
    NAME,
    NOTIFIER_DOWN,
    PHONE_STATES,
    ROUTE,
    World,
    expected_message,
    fields,
    local,
    only_outcome,
    outcomes_for,
    ride_leg,
    spec_for,
    spec_ride,
    spec_walk,
    trip,
    trips_for,
    walk_leg,
)

HOUR = 3600
LEAVE = local(2026, 3, 3, 8, 0)  # Tuesday, 08:00 local (EST)
DAY = date(2026, 3, 3)
LATE = 300  # slack that is late: under the 600 s margin
OK = 1500  # slack that is fine


def looks(world, start: float, slacks: list[int], **trip_kw) -> list:
    """One look per slack, 30 s apart from `start`, with trains of that slack; the outcomes."""
    outcomes = []
    for i, slack in enumerate(slacks):
        world.predictions.trips = trips_for(LEAVE, slack_s=slack, **trip_kw)
        outcomes.append(world.run(start + 30 * i))
    return outcomes


# ---- fixtures ----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pool(base_settings):
    settings = new_settings(base_settings, "watch")
    try:
        with psycopg.connect(settings.database_url, autocommit=True) as c:
            c.execute(f"CREATE SCHEMA {settings.db_schema}")
        pool = make_pool(settings, max_size=4)
        with pool.connection() as conn:
            migrate(conn)
        yield pool
        pool.close()
    finally:
        cleanup(settings)


@pytest.fixture
def world(pool):
    with pool.connection() as conn:
        conn.execute("DELETE FROM app_user")  # cascades to commutes, states and logs
    return World(pool)


def sent_once(world: World, user, body: str | None = None) -> None:
    """Exactly one message went out in total, to this user, optionally with this exact text."""
    assert [to for to, _ in world.notifier.sent] == [user.phone]
    if body is not None:
        assert world.notifier.sent[0][1] == body


# ---- the window --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("offset_s", "looked_at"),
    [
        (-HOUR - 1, False),
        (-HOUR, True),
        (-HOUR + 1, True),
        (-1800, True),
        (-1, True),
        (0, True),
        (1, False),
        (HOUR, False),
    ],
)
def test_a_commute_is_looked_at_only_from_one_lead_before_leave_until_leave(
    world, offset_s, looked_at
):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    outcomes = world.run(LEAVE + offset_s)
    if looked_at:
        assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
        assert len(world.notifier.sent) == 1
        assert world.state(cid) is not None
        assert len(world.log(cid)) == 1
    else:
        assert outcomes_for(outcomes, cid) == []
        assert world.notifier.attempts == []
        assert world.state_rows(cid) == []
        assert world.log(cid) == []


def test_a_commute_not_yet_in_its_window_is_picked_up_when_the_window_opens(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - HOUR - 1)
    world.run(LEAVE - HOUR)
    assert len(world.notifier.sent) == 1
    assert world.state(cid)["sent_count"] == 1


def test_the_window_is_measured_in_the_commutes_own_leave_time(world):
    user = world.add_user()
    morning = world.add_commute(user, name="Morning")
    evening_leave = local(2026, 3, 3, 18, 0)
    evening = world.add_commute(user, name="Evening", leave_time="18:00", arrive_by="19:00")
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE, trip_id="AM") + trips_for(
        evening_leave, slack_s=LATE, trip_id="PM"
    )
    outcomes = world.run(evening_leave - 600)
    assert outcomes_for(outcomes, morning) == []
    assert fields(only_outcome(outcomes, evening)) == (evening, "late", "problem", True, None)
    assert "Evening" in world.notifier.sent[0][1]


@pytest.mark.parametrize(
    ("lead_s", "offset_s", "looked_at"),
    [
        (600, -601, False),
        (600, -600, True),
        (600, 0, True),
        (7200, -7201, False),
        (7200, -7200, True),
        (7200, -HOUR - 1, True),
    ],
)
def test_the_lead_time_is_a_parameter_of_the_watcher(world, lead_s, offset_s, looked_at):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    outcomes = world.run(LEAVE + offset_s, world.watcher(lead_s=lead_s))
    assert bool(outcomes_for(outcomes, cid)) is looked_at
    assert len(world.notifier.sent) == (1 if looked_at else 0)
    assert (world.state(cid) is not None) is looked_at


def test_an_inactive_commute_is_skipped_even_inside_its_window(world):
    user = world.add_user()
    cid = world.add_commute(user, active=False)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    outcomes = world.run(LEAVE - 600)
    assert outcomes_for(outcomes, cid) == []
    assert world.notifier.attempts == []
    assert world.state_rows(cid) == []
    assert world.log(cid) == []


@pytest.mark.parametrize(
    ("days", "looked_at"),
    [
        ([2], True),
        ([1, 2, 3], True),
        ([1, 3, 4, 5, 6, 7], False),  # every day but Tuesday
        ([1, 3, 5], False),
        ([5], False),
    ],
)
def test_a_commute_is_looked_at_only_on_its_days(world, days, looked_at):
    user = world.add_user()
    cid = world.add_commute(user, days=days)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)  # 2026-03-03 is a Tuesday (2)
    outcomes = world.run(LEAVE - 600)
    assert bool(outcomes_for(outcomes, cid)) is looked_at
    assert len(world.notifier.sent) == (1 if looked_at else 0)
    assert (world.state(cid) is not None) is looked_at


def test_the_weekday_is_the_local_one_not_the_utc_one(world):
    """Tuesday 20:30 local is already Wednesday 01:30 in UTC."""
    leave = local(2026, 3, 3, 21, 0)
    user = world.add_user()
    on_tuesday = world.add_commute(
        user, name="Tue", days=[2], leave_time="21:00", arrive_by="22:00"
    )
    on_wednesday = world.add_commute(
        user, name="Wed", days=[3], leave_time="21:00", arrive_by="22:00"
    )
    world.predictions.trips = trips_for(leave, slack_s=LATE)
    outcomes = world.run(leave - 1800)
    assert fields(only_outcome(outcomes, on_tuesday)) == (on_tuesday, "late", "problem", True, None)
    assert outcomes_for(outcomes, on_wednesday) == []
    assert world.state_rows(on_wednesday) == []
    assert world.state_rows(on_tuesday)[0]["service_date"] == DAY


# ---- a problem, a worse problem, a recovery ----------------------------------------------------


def test_a_late_commute_sends_one_sms_to_the_verified_phone_with_the_leave_by_suggestion(world):
    user = world.add_user()
    cid = world.add_commute(user)
    # The 08:10 train (arrive 08:55, 5 min to spare) is late. Leaving at 07:53 catches the 07:58.
    trips = trips_for(LEAVE, slack_s=LATE) + [trip("EARLY", ROUTE, LEAVE - 120, LEAVE + 2280)]
    world.predictions.trips = trips

    outcomes = world.run(LEAVE - 1800)

    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    assert len(outcomes) == 1
    [(to, body)] = world.notifier.sent
    assert to == user.phone
    assert body == expected_message(NAME, spec_for(LEAVE), trips, "problem")
    assert NAME in body
    assert "8:55 AM" in body  # the arrival
    assert "7:53 AM" in body  # the leave-by
    assert body.isascii() and len(body) <= 160


def test_a_late_commute_with_no_better_train_is_still_sent_without_a_leave_by(world):
    user = world.add_user()
    cid = world.add_commute(user)
    trips = trips_for(LEAVE, slack_s=LATE)
    world.predictions.trips = trips
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    sent_once(world, user, expected_message(NAME, spec_for(LEAVE), trips, "problem"))
    assert "8:55 AM" in world.notifier.sent[0][1]


def test_the_message_is_sent_to_the_phone_that_belongs_to_the_commutes_user(world):
    user = world.add_user()
    world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 600)
    assert world.notifier.sent[0][0] == user.phone
    assert user.phone.startswith("+")


def test_a_sent_message_is_logged_and_the_state_is_saved(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 600)

    [row] = world.log(cid)
    assert row["kind"] == "problem"
    assert row["body"] == world.notifier.sent[0][1]
    assert row["error"] is None
    assert world.log_dates(cid) == [DAY]
    assert world.state_rows(cid) == [
        {
            "service_date": DAY,
            "status": "late",
            "sent_problem": True,
            "sent_count": 1,
            "last_sent_slack_s": LATE,
        }
    ]


def test_the_same_situation_on_the_next_run_sends_nothing(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 1800)
    before = world.state(cid)

    for minute in (1, 2, 10):
        outcomes = world.run(LEAVE - 1800 + minute * 60)
        assert fields(only_outcome(outcomes, cid)) == (cid, "late", None, False, None)

    assert len(world.notifier.sent) == 1
    assert len(world.log(cid)) == 1
    assert world.state(cid) == before


def test_one_watcher_object_can_run_many_times(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    watcher = world.watcher()
    first = world.run(LEAVE - 600, watcher)
    second = world.run(LEAVE - 570, watcher)
    assert fields(only_outcome(first, cid)) == (cid, "late", "problem", True, None)
    assert fields(only_outcome(second, cid)) == (cid, "late", None, False, None)
    assert len(world.notifier.sent) == 1


@pytest.mark.parametrize(
    ("worse_slack", "kind"),
    [
        (LATE - 300, "worse"),  # exactly WORSE_BY_S below the last message
        (LATE - 299, None),
        (LATE + 200, None),  # better, but still late
        (-900, "worse"),
    ],
)
def test_a_clearly_worse_late_commute_sends_a_worse_message(world, worse_slack, kind):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 1800)

    trips = trips_for(LEAVE, slack_s=worse_slack)
    world.predictions.trips = trips
    outcomes = world.run(LEAVE - 1740)

    assert fields(only_outcome(outcomes, cid)) == (cid, "late", kind, kind is not None, None)
    if kind is None:
        assert len(world.notifier.sent) == 1
        assert world.state(cid)["sent_count"] == 1
        assert world.state(cid)["last_sent_slack_s"] == LATE
    else:
        assert len(world.notifier.sent) == 2
        assert world.notifier.sent[1] == (
            user.phone,
            expected_message(NAME, spec_for(LEAVE), trips, "worse"),
        )
        assert [r["kind"] for r in world.log(cid)] == ["problem", "worse"]
        assert world.state(cid) == {
            "status": "late",
            "sent_problem": True,
            "sent_count": 2,
            "last_sent_slack_s": worse_slack,
        }


def test_a_gap_that_turns_into_a_late_commute_is_worse_even_by_a_little(world):
    user = world.add_user()
    cid = world.add_commute(user)
    # Gap: boards 08:20 (waits 900 s), arrives 08:50, exactly 600 s to spare, so not late.
    gap_trips = [trip("G", ROUTE, LEAVE + 1200, LEAVE + 2700)]
    world.predictions.trips = gap_trips
    first = world.run(LEAVE - 1800)
    assert fields(only_outcome(first, cid)) == (cid, "gap", "problem", True, None)
    assert world.state(cid)["last_sent_slack_s"] == 600

    # Late by 60 s more: far less than 300 s worse, but the status went from gap to late.
    late_trips = [trip("G", ROUTE, LEAVE + 1200, LEAVE + 2760)]
    world.predictions.trips = late_trips
    second = world.run(LEAVE - 1740)
    assert fields(only_outcome(second, cid)) == (cid, "late", "worse", True, None)
    assert world.notifier.sent[1][1] == expected_message(NAME, spec_for(LEAVE), late_trips, "worse")


def test_a_late_commute_that_becomes_only_a_gap_sends_nothing_but_keeps_the_problem_open(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 1800)

    world.predictions.trips = trips_for(LEAVE, slack_s=OK, wait_s=900)  # on time, long wait
    outcomes = world.run(LEAVE - 1740)

    assert fields(only_outcome(outcomes, cid)) == (cid, "gap", None, False, None)
    assert len(world.notifier.sent) == 1
    assert world.state(cid) == {
        "status": "gap",
        "sent_problem": True,
        "sent_count": 1,
        "last_sent_slack_s": LATE,
    }


def test_a_recovered_commute_sends_one_recovered_message(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 1800)

    # Recovery takes RECOVERY_LOOKS ok looks in a row; the one after it has nothing left to say.
    ok_trips = trips_for(LEAVE, slack_s=OK)
    runs = looks(world, LEAVE - 1740, [OK] * (RECOVERY_LOOKS + 1))
    assert [fields(only_outcome(r, cid)) for r in runs] == [
        *[(cid, "ok", None, False, None)] * (RECOVERY_LOOKS - 1),
        (cid, "ok", "recovered", True, None),
        (cid, "ok", None, False, None),
    ]
    assert len(world.notifier.sent) == 2
    assert len(world.notifier.sent) == 2
    body = world.notifier.sent[1][1]
    assert world.notifier.sent[1][0] == user.phone
    assert body == expected_message(NAME, spec_for(LEAVE), ok_trips, "recovered")
    assert NAME in body
    assert [r["kind"] for r in world.log(cid)] == ["problem", "recovered"]
    assert world.state(cid) == {
        "status": "ok",
        "sent_problem": False,
        "sent_count": 1,
        "last_sent_slack_s": LATE,
    }


def test_an_ok_commute_sends_nothing_but_its_state_is_saved(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=OK)
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, "ok", None, False, None)
    assert world.notifier.attempts == []
    assert world.log(cid) == []
    assert world.state_rows(cid) == [
        {
            "service_date": DAY,
            "status": "ok",
            "sent_problem": False,
            "sent_count": 0,
            "last_sent_slack_s": None,
        }
    ]


def test_a_problem_after_an_ok_start_is_a_normal_problem_message(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=OK)
    world.run(LEAVE - 1800)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    outcomes = world.run(LEAVE - 1740)
    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    assert len(world.notifier.sent) == 1


def test_the_stored_margin_decides_what_is_late(world):
    user = world.add_user()
    cid = world.add_commute(user, margin_s=1800)
    world.predictions.trips = trips_for(LEAVE, slack_s=OK)  # 1500 s to spare, under 1800
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)


@pytest.mark.parametrize(
    ("gap_s", "wait_s", "status", "kind"),
    [
        (600, 600, "ok", None),  # a wait equal to gap_s is fine
        (600, 601, "gap", "problem"),
        (1200, 900, "ok", None),
        (300, 301, "gap", "problem"),
    ],
)
def test_the_stored_gap_decides_what_is_a_long_wait(world, gap_s, wait_s, status, kind):
    user = world.add_user()
    cid = world.add_commute(user, gap_s=gap_s)
    world.predictions.trips = trips_for(LEAVE, slack_s=OK, wait_s=wait_s)
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, status, kind, kind is not None, None)


def test_a_late_commute_with_a_gap_is_reported_as_late(world):
    user = world.add_user()
    cid = world.add_commute(user)
    trips = trips_for(LEAVE, slack_s=LATE, wait_s=900)
    world.predictions.trips = trips
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    sent_once(world, user, expected_message(NAME, spec_for(LEAVE), trips, "problem"))


def test_a_gap_only_problem_sends_a_message_about_the_wait(world):
    user = world.add_user()
    cid = world.add_commute(user)
    trips = trips_for(LEAVE, slack_s=OK, wait_s=900)  # on time, but a 15 minute wait
    world.predictions.trips = trips
    outcomes = world.run(LEAVE - 600)

    assert fields(only_outcome(outcomes, cid)) == (cid, "gap", "problem", True, None)
    [(to, body)] = world.notifier.sent
    assert to == user.phone
    assert body == expected_message(NAME, spec_for(LEAVE), trips, "problem")
    assert NAME in body
    assert "15 min" in body
    assert world.state(cid) == {
        "status": "gap",
        "sent_problem": True,
        "sent_count": 1,
        "last_sent_slack_s": OK,
    }
    assert [r["kind"] for r in world.log(cid)] == ["problem"]


def test_a_gap_that_stays_a_gap_is_sent_once(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=OK, wait_s=900)
    world.run(LEAVE - 1800)
    outcomes = world.run(LEAVE - 1740)
    assert fields(only_outcome(outcomes, cid)) == (cid, "gap", None, False, None)
    assert len(world.notifier.sent) == 1


def test_the_stored_legs_and_walks_are_replayed_in_order(world):
    """A ride, a walk of 240 s, then a ride on another route in the other direction."""
    user = world.add_user()
    legs = [
        ride_leg("R1", "S01", "S02", "N"),
        walk_leg(240),
        ride_leg("R2", "S03", "S04", "S"),
    ]
    cid = world.add_commute(user, legs=legs, start_walk_s=300, end_walk_s=300)
    # t=08:05 board R1 08:07, arrive 08:20, walk to 08:24. The R2 at 08:23 is missed, the one at
    # 08:30 arrives 08:55, so the commute arrives 09:00 with no time to spare.
    trips = [
        trip("A", "R1", LEAVE + 420, LEAVE + 1200, from_station="S01", to_station="S02"),
        trip(
            "B1",
            "R2",
            LEAVE + 1380,
            LEAVE + 2000,
            from_station="S03",
            to_station="S04",
            direction="S",
        ),
        trip(
            "B2",
            "R2",
            LEAVE + 1800,
            LEAVE + 3300,
            from_station="S03",
            to_station="S04",
            direction="S",
        ),
    ]
    world.predictions.trips = trips
    spec_legs = [
        spec_ride("R1", "S01", "S02", "N"),
        spec_walk(240),
        spec_ride("R2", "S03", "S04", "S"),
    ]
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    sent_once(
        world, user, expected_message(NAME, spec_for(LEAVE, legs=spec_legs), trips, "problem")
    )
    assert "9:00 AM" in world.notifier.sent[0][1]
    assert world.state(cid)["last_sent_slack_s"] == 0


# ---- the cap and the date ----------------------------------------------------------------------


def test_at_most_three_problem_and_worse_messages_are_sent_per_date(world):
    user = world.add_user()
    cid = world.add_commute(user)
    expected = [
        (590, "problem"),
        (290, "worse"),  # 300 below the last message
        (-10, "worse"),
        (-310, None),  # would be worse, but the cap is reached
        (-910, None),
    ]
    for i, (slack, kind) in enumerate(expected):
        world.predictions.trips = trips_for(LEAVE, slack_s=slack)
        outcomes = world.run(LEAVE - 1800 + 30 * i)
        assert fields(only_outcome(outcomes, cid)) == (cid, "late", kind, kind is not None, None)

    assert len(world.notifier.sent) == 3
    assert [r["kind"] for r in world.log(cid)] == ["problem", "worse", "worse"]
    assert world.state(cid) == {
        "status": "late",
        "sent_problem": True,
        "sent_count": 3,
        "last_sent_slack_s": -10,
    }


def test_recovered_messages_do_not_count_towards_the_cap_and_are_not_capped(world):
    user = world.add_user()
    cid = world.add_commute(user)
    spells = ([LATE] + [OK] * RECOVERY_LOOKS) * 4  # four late spells, each followed by recovery
    runs = looks(world, LEAVE - 1800, spells)
    kinds = [only_outcome(r, cid).kind for r in runs]

    # Three problems, each followed by its recovery. The fourth late spell is not announced.
    quiet = [None] * (RECOVERY_LOOKS - 1)
    assert kinds == [
        *["problem", *quiet, "recovered"] * 3,
        *[None] * (RECOVERY_LOOKS + 1),
    ]
    assert [r["kind"] for r in world.log(cid)] == ["problem", "recovered"] * 3
    assert len(world.notifier.sent) == 6
    assert world.state(cid) == {
        "status": "ok",
        "sent_problem": False,
        "sent_count": 3,
        "last_sent_slack_s": LATE,
    }


def test_a_capped_problem_still_saves_the_new_status(world):
    user = world.add_user()
    cid = world.add_commute(user)
    spells = ([LATE] + [OK] * RECOVERY_LOOKS) * 3
    looks(world, LEAVE - 1800, spells)
    # Late again, with a long wait: capped, so nothing is sent, but the status is saved.
    looks(world, LEAVE - 1800 + 30 * len(spells), [LATE], wait_s=900)
    assert world.state(cid)["status"] == "late"
    assert world.state(cid)["sent_problem"] is False
    assert len(world.notifier.sent) == 6


def test_a_new_local_date_starts_fresh_with_its_own_state_and_cap(world):
    user = world.add_user()
    cid = world.add_commute(user)
    for i, slack in enumerate([590, 290, -10, -310]):  # tuesday: the cap is reached
        world.predictions.trips = trips_for(LEAVE, slack_s=slack)
        world.run(LEAVE - 1800 + 30 * i)
    assert len(world.notifier.sent) == 3

    wednesday = local(2026, 3, 4, 8, 0)
    trips = trips_for(wednesday, slack_s=-310)
    world.predictions.trips = trips
    outcomes = world.run(wednesday - 600)

    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    assert len(world.notifier.sent) == 4
    assert world.notifier.sent[3][1] == expected_message(
        NAME, spec_for(wednesday), trips, "problem"
    )
    assert world.log_dates(cid) == [DAY, DAY, DAY, date(2026, 3, 4)]
    assert [(r["service_date"], r["sent_count"]) for r in world.state_rows(cid)] == [
        (DAY, 3),
        (date(2026, 3, 4), 1),
    ]


def test_a_connection_on_the_edge_sends_one_message_not_one_per_flip(world):
    """The verdict flips at every look (a connection made, then missed, then made ...).

    Before the ok looks were counted, this sent a problem and a recovery for every flip, up to six
    messages in three minutes. It sends the one problem, and stays quiet until the trains settle.
    """
    user = world.add_user()
    cid = world.add_commute(user)
    flips = [LATE, OK] * 20 + [LATE]
    runs = looks(world, LEAVE - 1800, flips)
    kinds = [only_outcome(r, cid).kind for r in runs]
    assert kinds == ["problem"] + [None] * (len(flips) - 1)
    assert len(world.notifier.sent) == 1
    assert [r["kind"] for r in world.log(cid)] == ["problem"]

    # The trains settle: recovery comes on the last of the ok looks in a row.
    runs = looks(world, LEAVE - 1800 + 30 * len(flips), [OK] * RECOVERY_LOOKS)
    assert [only_outcome(r, cid).kind for r in runs] == [
        *[None] * (RECOVERY_LOOKS - 1),
        "recovered",
    ]
    assert [r["kind"] for r in world.log(cid)] == ["problem", "recovered"]


def test_an_open_problem_does_not_carry_over_to_the_next_date(world):
    """Late on Tuesday and never recovered. Wednesday is ok: nothing to recover from."""
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 600)

    wednesday = local(2026, 3, 4, 8, 0)
    world.predictions.trips = trips_for(wednesday, slack_s=OK)
    outcomes = world.run(wednesday - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, "ok", None, False, None)
    assert len(world.notifier.sent) == 1


# ---- unknown -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "trips",
    [
        pytest.param([], id="no_predictions"),
        pytest.param(trips_for(LEAVE, slack_s=LATE, route_id="OTHER"), id="other_route_only"),
        pytest.param(
            [trip("W", ROUTE, LEAVE + 600, LEAVE + 2000, direction="S")], id="other_direction"
        ),
        pytest.param(
            [trip("W", ROUTE, LEAVE + 600, LEAVE + 2000, from_station="S09")],
            id="station_not_called_at",
        ),
        pytest.param([trip("W", ROUTE, LEAVE - 600, LEAVE + 700)], id="train_already_gone"),
    ],
)
def test_an_unknown_commute_sends_nothing_and_saves_nothing(world, trips):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, cid)) == (cid, "unknown", None, False, None)
    assert world.notifier.attempts == []
    assert world.state_rows(cid) == []
    assert world.log(cid) == []


def test_an_unknown_run_leaves_an_open_problem_alone(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 1800)
    saved = world.state(cid)

    world.predictions.trips = []
    outcomes = world.run(LEAVE - 1740)
    assert fields(only_outcome(outcomes, cid)) == (cid, "unknown", None, False, None)
    assert world.state(cid) == saved
    assert len(world.notifier.sent) == 1

    runs = looks(world, LEAVE - 1680, [OK] * RECOVERY_LOOKS)
    assert fields(only_outcome(runs[-1], cid)) == (cid, "ok", "recovered", True, None)


def test_an_unknown_commute_does_not_stop_the_others(world):
    user = world.add_user()
    lost = world.add_commute(user, name="Lost", legs=[ride_leg("NOPE")])
    found = world.add_commute(user, name="Found")
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, lost)) == (lost, "unknown", None, False, None)
    assert fields(only_outcome(outcomes, found)) == (found, "late", "problem", True, None)
    assert len(world.notifier.sent) == 1


# ---- who can be texted -------------------------------------------------------------------------


@pytest.mark.parametrize("phone_state", PHONE_STATES)
def test_a_user_who_cannot_be_texted_gets_nothing_and_no_state_is_saved(world, phone_state):
    user = world.add_user(phone_state=phone_state)
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)

    outcomes = world.run(LEAVE - 1800)

    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", False, None)
    assert world.notifier.attempts == []
    assert world.state_rows(cid) == []
    assert world.log(cid) == []


@pytest.mark.parametrize("phone_state", PHONE_STATES)
def test_once_the_phone_is_verified_the_same_problem_is_sent(world, phone_state):
    user = world.add_user(phone_state=phone_state)
    cid = world.add_commute(user)
    trips = trips_for(LEAVE, slack_s=LATE)
    world.predictions.trips = trips
    world.run(LEAVE - 1800)
    world.run(LEAVE - 1770)
    assert world.notifier.attempts == []

    world.verify(user)
    outcomes = world.run(LEAVE - 1740)

    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    sent_once(world, user, expected_message(NAME, spec_for(LEAVE), trips, "problem"))
    assert world.state(cid)["sent_count"] == 1
    assert [r["kind"] for r in world.log(cid)] == ["problem"]


def test_a_user_without_a_phone_does_not_block_other_users(world):
    nobody = world.add_user("nobody", phone_state="none")
    somebody = world.add_user("somebody")
    skipped = world.add_commute(nobody, name="Skipped")
    reached = world.add_commute(somebody, name="Reached")
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    outcomes = world.run(LEAVE - 600)
    assert fields(only_outcome(outcomes, skipped)) == (skipped, "late", "problem", False, None)
    assert fields(only_outcome(outcomes, reached)) == (reached, "late", "problem", True, None)
    sent_once(world, somebody)


def test_a_problem_that_cannot_be_texted_is_not_a_recovery_later(world):
    """No message went out, so an ok run must not announce a recovery."""
    user = world.add_user(phone_state="none")
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 1800)
    world.verify(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=OK)
    outcomes = world.run(LEAVE - 1740)
    assert fields(only_outcome(outcomes, cid)) == (cid, "ok", None, False, None)
    assert world.notifier.attempts == []


# ---- a failing notifier ------------------------------------------------------------------------


def test_a_failing_notifier_gives_an_error_outcome_and_saves_no_state(world):
    user = world.add_user()
    cid = world.add_commute(user)
    trips = trips_for(LEAVE, slack_s=LATE)
    world.predictions.trips = trips
    world.notifier.fail_all = True

    outcomes = world.run(LEAVE - 1800)

    out = only_outcome(outcomes, cid)
    assert (out.commute_id, out.status, out.kind, out.sent) == (cid, "late", "problem", False)
    assert out.error and NOTIFIER_DOWN in str(out.error)
    assert world.notifier.sent == []
    assert len(world.notifier.attempts) == 1
    assert world.state_rows(cid) == []
    # The failure is logged with its error and the text that could not be sent.
    [row] = world.log(cid)
    assert row["kind"] == "problem"
    assert row["body"] == world.notifier.attempts[0][1]
    assert row["error"] and NOTIFIER_DOWN in row["error"]
    assert world.log_dates(cid) == [DAY]


def test_after_a_failure_the_next_run_retries_and_sends_once(world):
    user = world.add_user()
    cid = world.add_commute(user)
    trips = trips_for(LEAVE, slack_s=LATE)
    world.predictions.trips = trips
    world.notifier.fail_all = True
    world.run(LEAVE - 1800)

    world.notifier.fail_all = False
    retry = world.run(LEAVE - 1770)
    again = world.run(LEAVE - 1740)

    assert fields(only_outcome(retry, cid)) == (cid, "late", "problem", True, None)
    assert fields(only_outcome(again, cid)) == (cid, "late", None, False, None)
    sent_once(world, user, expected_message(NAME, spec_for(LEAVE), trips, "problem"))
    # The failed attempt was not a message: it does not count towards the cap.
    assert world.state(cid) == {
        "status": "late",
        "sent_problem": True,
        "sent_count": 1,
        "last_sent_slack_s": LATE,
    }
    failed, sent = world.log(cid)
    assert failed["error"] and sent["error"] is None
    assert (failed["kind"], sent["kind"]) == ("problem", "problem")


def test_a_failure_does_not_use_up_the_cap(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.notifier.fail_all = True
    for i in range(5):
        world.run(LEAVE - 1800 + 30 * i)
    world.notifier.fail_all = False
    outcomes = world.run(LEAVE - 1000)
    assert fields(only_outcome(outcomes, cid)) == (cid, "late", "problem", True, None)
    assert world.state(cid)["sent_count"] == 1


def test_a_failed_recovered_message_is_retried(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 1800)

    world.notifier.fail_all = True
    runs = looks(world, LEAVE - 1740, [OK] * RECOVERY_LOOKS)
    for quiet in runs[:-1]:  # nothing is due yet, so nothing is tried
        assert fields(only_outcome(quiet, cid)) == (cid, "ok", None, False, None)
    out = only_outcome(runs[-1], cid)
    assert (out.status, out.kind, out.sent) == ("ok", "recovered", False)
    assert out.error
    # The failed look is rolled back: the state is the one of the look before, one short.
    assert world.state(cid)["status"] == "ok"
    assert world.state(cid)["sent_problem"] is True
    assert world.ok_looks(cid) == RECOVERY_LOOKS - 1

    world.notifier.fail_all = False
    outcomes = looks(world, LEAVE - 1740 + 30 * RECOVERY_LOOKS, [OK])[0]
    assert fields(only_outcome(outcomes, cid)) == (cid, "ok", "recovered", True, None)
    assert world.state(cid)["sent_problem"] is False
    assert len(world.notifier.sent) == 2


def test_a_failure_for_one_user_does_not_stop_the_other_commutes(world):
    broken = world.add_user("broken")
    fine = world.add_user("fine")
    first = world.add_commute(broken, name="First")
    second = world.add_commute(fine, name="Second")
    third = world.add_commute(broken, name="Third")
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.notifier.fail_to = {broken.phone}

    outcomes = world.run(LEAVE - 600)

    assert len(outcomes) == 3
    for cid in (first, third):
        out = only_outcome(outcomes, cid)
        assert (out.status, out.kind, out.sent) == ("late", "problem", False)
        assert out.error and NOTIFIER_DOWN in str(out.error)
        assert world.state_rows(cid) == []
        assert world.log(cid)[0]["error"]
    assert fields(only_outcome(outcomes, second)) == (second, "late", "problem", True, None)
    assert world.state(second)["sent_count"] == 1
    sent_once(world, fine)
    assert "Second" in world.notifier.sent[0][1]


def test_a_notifier_that_blows_up_unexpectedly_does_not_stop_the_other_commutes(world):
    broken = world.add_user("broken")
    fine = world.add_user("fine")
    bad = world.add_commute(broken, name="Bad")
    good = world.add_commute(fine, name="Good")
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.notifier.crash_to = {broken.phone}

    outcomes = world.run(LEAVE - 600)

    out = only_outcome(outcomes, bad)
    assert out.sent is False
    assert out.error and "blew up" in str(out.error)
    assert fields(only_outcome(outcomes, good)) == (good, "late", "problem", True, None)
    sent_once(world, fine)


# ---- one commute failing -----------------------------------------------------------------------


def test_a_commute_that_fails_unexpectedly_has_an_error_and_does_not_stop_the_others(world):
    first = world.add_user("first")
    second = world.add_user("second")
    ok_before = world.add_commute(first, name="Before")
    broken = world.add_commute(second, name="Broken", legs=[ride_leg("RBAD")])
    ok_after = world.add_commute(first, name="After")
    world.refuse_state_for(broken)  # the broken commute is ok, so saving its state is all it does
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE) + trips_for(
        LEAVE, slack_s=OK, route_id="RBAD", trip_id="bad"
    )

    outcomes = world.run(LEAVE - 600)

    bad = only_outcome(outcomes, broken)
    assert bad.sent is False
    assert bad.error
    assert fields(only_outcome(outcomes, ok_before)) == (ok_before, "late", "problem", True, None)
    assert fields(only_outcome(outcomes, ok_after)) == (ok_after, "late", "problem", True, None)
    assert [to for to, _ in world.notifier.sent] == [first.phone, first.phone]
    assert {("Before" in b, "After" in b) for _, b in world.notifier.sent} == {
        (True, False),
        (False, True),
    }
    assert world.state_rows(broken) == []
    assert world.state(ok_before)["sent_count"] == 1
    assert world.state(ok_after)["sent_count"] == 1


def test_a_commute_that_keeps_failing_does_not_stop_the_others_on_later_runs(world):
    bad_user = world.add_user("bad")
    good_user = world.add_user("good")
    bad = world.add_commute(bad_user, legs=[ride_leg("RBAD")])
    good = world.add_commute(good_user)
    world.refuse_state_for(bad)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE) + trips_for(
        LEAVE, slack_s=OK, route_id="RBAD", trip_id="bad"
    )

    for i in range(3):
        outcomes = world.run(LEAVE - 600 + 30 * i)
        assert only_outcome(outcomes, bad).error
        assert only_outcome(outcomes, good).error is None

    sent_once(world, good_user)


# ---- several users and commutes ----------------------------------------------------------------


def test_each_user_gets_only_their_own_messages(world):
    alice = world.add_user("alice")
    bob = world.add_user("bob")
    dave = world.add_user("dave")
    carol = world.add_user("carol")
    a1 = world.add_commute(alice, name="Alice one", legs=[ride_leg("RA")])
    a2 = world.add_commute(alice, name="Alice two", legs=[ride_leg("RB")])
    b1 = world.add_commute(bob, name="Bob only", legs=[ride_leg("RC")])
    d1 = world.add_commute(dave, name="Dave fine", legs=[ride_leg("RD")])
    c1 = world.add_commute(
        carol, name="Carol later", legs=[ride_leg("RA")], leave_time="18:00", arrive_by="19:00"
    )
    world.predictions.trips = (
        trips_for(LEAVE, slack_s=LATE, route_id="RA", trip_id="ta")
        + trips_for(LEAVE, slack_s=100, route_id="RB", trip_id="tb")
        + trips_for(LEAVE, slack_s=0, route_id="RC", trip_id="tc")
        + trips_for(LEAVE, slack_s=OK, route_id="RD", trip_id="td")
    )

    outcomes = world.run(LEAVE - 600)

    assert len(outcomes) == 4
    assert fields(only_outcome(outcomes, a1)) == (a1, "late", "problem", True, None)
    assert fields(only_outcome(outcomes, a2)) == (a2, "late", "problem", True, None)
    assert fields(only_outcome(outcomes, b1)) == (b1, "late", "problem", True, None)
    assert fields(only_outcome(outcomes, d1)) == (d1, "ok", None, False, None)
    assert outcomes_for(outcomes, c1) == []

    alice_bodies = world.notifier.bodies_to(alice.phone)
    assert len(alice_bodies) == 2
    assert sorted("Alice one" in b for b in alice_bodies) == [False, True]
    assert sorted("Alice two" in b for b in alice_bodies) == [False, True]
    [bob_body] = world.notifier.bodies_to(bob.phone)
    assert "Bob only" in bob_body
    assert world.notifier.bodies_to(dave.phone) == []
    assert world.notifier.bodies_to(carol.phone) == []
    assert len(world.notifier.sent) == 3

    assert len(world.log(a1)) == 1 and "Alice one" in world.log(a1)[0]["body"]
    assert len(world.log(a2)) == 1 and "Alice two" in world.log(a2)[0]["body"]
    assert len(world.log(b1)) == 1 and "Bob only" in world.log(b1)[0]["body"]
    assert world.log(d1) == [] and world.log(c1) == []
    assert world.state(d1)["status"] == "ok"
    assert world.state(b1)["last_sent_slack_s"] == 0
    assert world.state_rows(c1) == []


def test_two_commutes_of_one_user_have_separate_states(world):
    user = world.add_user()
    one = world.add_commute(user, name="One", legs=[ride_leg("RA")])
    two = world.add_commute(user, name="Two", legs=[ride_leg("RB")])
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE, route_id="RA", trip_id="ta")
    world.predictions.trips += trips_for(LEAVE, slack_s=OK, route_id="RB", trip_id="tb")
    world.run(LEAVE - 1800)

    outcomes = []
    for i in range(RECOVERY_LOOKS):  # one recovers after its ok looks, two stays late
        world.predictions.trips = trips_for(LEAVE, slack_s=OK, route_id="RA", trip_id="ta")
        world.predictions.trips += trips_for(LEAVE, slack_s=LATE, route_id="RB", trip_id="tb")
        outcomes.append(world.run(LEAVE - 1740 + 30 * i))

    assert fields(only_outcome(outcomes[0], two)) == (two, "late", "problem", True, None)
    assert fields(only_outcome(outcomes[0], one)) == (one, "ok", None, False, None)
    assert fields(only_outcome(outcomes[-1], one)) == (one, "ok", "recovered", True, None)
    assert fields(only_outcome(outcomes[-1], two)) == (two, "late", None, False, None)
    assert [r["kind"] for r in world.log(one)] == ["problem", "recovered"]
    assert [r["kind"] for r in world.log(two)] == ["problem"]


def test_with_no_commutes_a_run_does_nothing(world):
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    assert world.run(LEAVE - 600) == []
    assert world.notifier.attempts == []


def test_outcomes_are_outcome_records(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    [out] = world.run(LEAVE - 600)
    assert isinstance(out, watch.Outcome)
    assert out.commute_id == cid
    assert out.status == "late"
    assert out.kind == "problem"
    assert out.sent is True
    assert out.error is None


# ---- two watchers ------------------------------------------------------------------------------


def test_two_watchers_running_the_same_minute_send_once_in_total(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    first = world.watcher()
    second = world.watcher()

    one = world.run(LEAVE - 600, first)
    two = world.run(LEAVE - 600, second)

    assert fields(only_outcome(one, cid)) == (cid, "late", "problem", True, None)
    assert fields(only_outcome(two, cid)) == (cid, "late", None, False, None)
    assert len(world.notifier.sent) == 1
    assert len(world.log(cid)) == 1
    assert world.state(cid)["sent_count"] == 1


def test_the_state_lives_in_the_database_not_in_the_watcher(world):
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(LEAVE, slack_s=LATE)
    world.run(LEAVE - 600, world.watcher())
    # A brand new watcher with a brand new notifier still knows the problem was announced.
    world.run(LEAVE - 570, world.watcher())
    # Each ok look is a new watcher too: the run of ok looks is kept in the database as well.
    world.predictions.trips = trips_for(LEAVE, slack_s=OK)
    for i in range(RECOVERY_LOOKS - 1):
        quiet = world.run(LEAVE - 540 + 30 * i, world.watcher())
        assert fields(only_outcome(quiet, cid)) == (cid, "ok", None, False, None)
        assert world.ok_looks(cid) == i + 1
    outcomes = world.run(LEAVE - 540 + 30 * (RECOVERY_LOOKS - 1), world.watcher())
    assert fields(only_outcome(outcomes, cid)) == (cid, "ok", "recovered", True, None)
    assert world.ok_looks(cid) == 0


# ---- daylight saving time ----------------------------------------------------------------------

SPRING = (2026, 3, 8, 12)  # 08:00 EDT is 12:00 UTC (the clocks went forward at 02:00)
FALL = (2026, 11, 1, 13)  # 08:00 EST is 13:00 UTC (the clocks went back at 02:00)
DST_DAYS = [pytest.param(SPRING, id="spring_forward"), pytest.param(FALL, id="fall_back")]


def _dst_leave(day: tuple[int, int, int, int]) -> int:
    year, month, d, utc_hour = day
    leave = local(year, month, d, 8, 0)
    assert leave == int(datetime(year, month, d, utc_hour, 0, tzinfo=UTC).timestamp())
    return leave


@pytest.mark.parametrize("day", DST_DAYS)
def test_the_window_opens_at_the_right_utc_instant_on_a_dst_day(world, day):
    leave = _dst_leave(day)
    user = world.add_user()
    cid = world.add_commute(user)  # every day, 08:00 local
    trips = trips_for(leave, slack_s=LATE)
    world.predictions.trips = trips

    assert outcomes_for(world.run(leave - HOUR - 1), cid) == []
    assert world.notifier.attempts == []
    opened = world.run(leave - HOUR)

    assert fields(only_outcome(opened, cid)) == (cid, "late", "problem", True, None)
    [(to, body)] = world.notifier.sent
    assert to == user.phone
    assert body == expected_message(NAME, spec_for(leave), trips, "problem")
    assert "8:55 AM" in body  # local time, whatever the UTC offset of the day
    assert world.state_rows(cid)[0]["service_date"] == date(*day[:3])


@pytest.mark.parametrize("day", DST_DAYS)
def test_the_window_closes_at_the_right_utc_instant_on_a_dst_day(world, day):
    leave = _dst_leave(day)
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(leave, slack_s=LATE)

    assert outcomes_for(world.run(leave + 1), cid) == []
    assert world.notifier.attempts == []
    assert world.state_rows(cid) == []
    assert fields(only_outcome(world.run(leave), cid)) == (cid, "late", "problem", True, None)


@pytest.mark.parametrize(
    ("day", "lead_s"),
    [pytest.param(SPRING, 7 * HOUR, id="spring_forward"), pytest.param(FALL, 8 * HOUR, id="fall")],
)
def test_the_lead_counts_elapsed_seconds_across_a_dst_change(world, day, lead_s):
    """Leave minus the lead is a duration on the epoch, not a wall clock subtraction."""
    leave = _dst_leave(day)
    user = world.add_user()
    cid = world.add_commute(user)
    world.predictions.trips = trips_for(leave, slack_s=LATE)
    watcher = world.watcher(lead_s=lead_s)

    assert outcomes_for(world.run(leave - lead_s - 1, watcher), cid) == []
    assert fields(only_outcome(world.run(leave - lead_s, watcher), cid)) == (
        cid,
        "late",
        "problem",
        True,
        None,
    )
    assert world.state_rows(cid)[0]["service_date"] == date(*day[:3])


@pytest.mark.parametrize("day", DST_DAYS)
def test_the_message_on_a_dst_day_shows_local_times_and_the_leave_by(world, day):
    leave = _dst_leave(day)
    user = world.add_user()
    world.add_commute(user)
    early = trip("EARLY", ROUTE, leave - 120, leave + 2280)
    trips = trips_for(leave, slack_s=LATE) + [early]
    world.predictions.trips = trips
    world.run(leave - 600)
    [(_, body)] = world.notifier.sent
    assert "8:55 AM" in body and "7:53 AM" in body
    assert body == expected_message(NAME, spec_for(leave), trips, "problem")
