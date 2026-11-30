"""Deciding whether to send an SMS, how it reads, and the notifiers (design doc 15.6).

`decide` and `format_message` are pure.
`TwilioNotifier` is run against an httpx mock transport, so nothing here touches the network.
"""

from __future__ import annotations

import base64
import dataclasses
import logging
import re
import socket
from datetime import datetime
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import notify
from app.commutes import Leg, LegResult, Verdict
from app.notify import (
    MAX_PROBLEM_MESSAGES,
    RECOVERY_LOOKS,
    WORSE_BY_S,
    Decision,
    LogNotifier,
    NotifyError,
    NotifyState,
    TwilioNotifier,
    decide,
    format_message,
)

NEW_YORK = ZoneInfo("America/New_York")


def local(year: int, month: int, day: int, hour: int, minute: int) -> int:
    """Epoch seconds of a New York wall clock time."""
    return int(datetime(year, month, day, hour, minute, tzinfo=NEW_YORK).timestamp())


# Winter Thursday, 8:50 AM in New York.
ARRIVAL = local(2026, 1, 15, 8, 50)
LEAVE_BY = local(2026, 1, 15, 8, 22)


def make_verdict(
    status: str,
    slack_s: int | None = None,
    *,
    arrival: int | None = ARRIVAL,
    gap_leg: int | None = None,
    unknown_leg: int | None = None,
    waits: tuple[int, ...] = (0, 180, 0, 840),
) -> Verdict:
    """A verdict with a walk, a ride, a walk and a ride, `waits` being the wait at each leg."""
    legs = (
        Leg(kind="walk", walk_s=300),
        Leg(kind="ride", route_id="A", from_station="A27", to_station="A32", direction="S"),
        Leg(kind="walk", walk_s=120),
        Leg(kind="ride", route_id="F", from_station="D20", to_station="D21", direction="N"),
    )
    results = tuple(
        LegResult(
            leg=leg,
            start=ARRIVAL - 3000 + 600 * i,
            board=None if leg.kind == "walk" else ARRIVAL - 2900 + 600 * i,
            end=ARRIVAL - 2400 + 600 * i,
            wait_s=wait,
            trip_id=None if leg.kind == "walk" else f"trip-{i}",
        )
        for i, (leg, wait) in enumerate(zip(legs, waits, strict=True))
    )
    if status == "unknown":
        return Verdict(
            status="unknown",
            arrival=None,
            slack_s=None,
            legs=results[:2],
            gap_leg=None,
            unknown_leg=2 if unknown_leg is None else unknown_leg,
        )
    return Verdict(
        status=status,
        arrival=arrival,
        slack_s=slack_s,
        legs=results,
        gap_leg=gap_leg,
        unknown_leg=None,
    )


def late(slack_s: int) -> Verdict:
    return make_verdict("late", slack_s)


def gap(slack_s: int = 900) -> Verdict:
    return make_verdict("gap", slack_s, gap_leg=3)


def ok(slack_s: int = 900) -> Verdict:
    return make_verdict("ok", slack_s)


def unknown() -> Verdict:
    return make_verdict("unknown")


def state(
    status: str,
    sent_problem: bool = False,
    sent_count: int = 0,
    last: int | None = None,
    ok_looks: int = 0,
) -> NotifyState:
    return NotifyState(
        status=status,
        sent_problem=sent_problem,
        sent_count=sent_count,
        last_sent_slack_s=last,
        ok_looks=ok_looks,
    )


# --- constants --------------------------------------------------------------------------------


def test_constants_are_the_ones_in_the_design():
    assert MAX_PROBLEM_MESSAGES == 3
    assert WORSE_BY_S == 300
    assert RECOVERY_LOOKS == 4


def test_notifier_protocol_and_both_notifiers_have_send():
    assert hasattr(notify, "Notifier")
    assert callable(LogNotifier().send)
    assert callable(TwilioNotifier("AC1", "token", "+15550001111").send)
    assert issubclass(NotifyError, Exception)


# --- decide: the whole state machine, one transition per row -----------------------------------

# (previous, verdict, expected kind, expected state)
TRANSITIONS = {
    # A first look at a problem sends, from nothing or from a quiet day.
    "none-to-late": (None, late(-120), "problem", state("late", True, 1, -120)),
    "none-to-gap": (None, gap(900), "problem", state("gap", True, 1, 900)),
    "ok-to-late": (state("ok"), late(120), "problem", state("late", True, 1, 120)),
    "ok-to-gap": (state("ok"), gap(700), "problem", state("gap", True, 1, 700)),
    "late-with-positive-slack": (None, late(599), "problem", state("late", True, 1, 599)),
    # A problem after a recovery sends again, and keeps counting.
    "recovered-then-new-late": (
        state("ok", False, 1, -100),
        late(-50),
        "problem",
        state("late", True, 2, -50),
    ),
    "recovered-then-new-gap": (
        state("ok", False, 2, -100),
        gap(800),
        "problem",
        state("gap", True, 3, 800),
    ),
    # Unknown says nothing and changes nothing.
    "none-and-unknown": (None, unknown(), None, None),
    "ok-and-unknown": (state("ok"), unknown(), None, state("ok")),
    "late-sent-and-unknown": (
        state("late", True, 1, -120),
        unknown(),
        None,
        state("late", True, 1, -120),
    ),
    "gap-sent-and-unknown": (
        state("gap", True, 2, 900),
        unknown(),
        None,
        state("gap", True, 2, 900),
    ),
    "capped-and-unknown": (
        state("late", True, 3, -120),
        unknown(),
        None,
        state("late", True, 3, -120),
    ),
    # The same problem again is not repeated.
    "same-late-again": (
        state("late", True, 1, -120),
        late(-120),
        None,
        state("late", True, 1, -120),
    ),
    "same-gap-again": (state("gap", True, 1, 900), gap(900), None, state("gap", True, 1, 900)),
    "late-a-bit-worse-than-the-last-message": (
        state("late", True, 1, -120),
        late(-120 - WORSE_BY_S + 1),
        None,
        state("late", True, 1, -120),
    ),
    "late-better-than-the-last-message": (
        state("late", True, 1, -120),
        late(-60),
        None,
        state("late", True, 1, -120),
    ),
    "gap-a-bit-worse-than-the-last-message": (
        state("gap", True, 1, 1500),
        gap(1500 - WORSE_BY_S + 1),
        None,
        state("gap", True, 1, 1500),
    ),
    # Worse because the status went from gap to late, whatever the slack.
    "gap-to-late-slack-much-lower": (
        state("gap", True, 1, 900),
        late(-30),
        "worse",
        state("late", True, 2, -30),
    ),
    "gap-to-late-slack-barely-lower": (
        state("gap", True, 1, 300),
        late(290),
        "worse",
        state("late", True, 2, 290),
    ),
    "gap-to-late-slack-higher": (
        state("gap", True, 1, 100),
        late(500),
        "worse",
        state("late", True, 2, 500),
    ),
    # Worse because the slack dropped by exactly WORSE_BY_S since the last message, or more.
    "late-worse-by-exactly-the-threshold": (
        state("late", True, 1, -120),
        late(-120 - WORSE_BY_S),
        "worse",
        state("late", True, 2, -120 - WORSE_BY_S),
    ),
    "late-worse-by-one-second-less": (
        state("late", True, 1, -120),
        late(-120 - WORSE_BY_S + 1),
        None,
        state("late", True, 1, -120),
    ),
    "late-worse-by-much-more": (
        state("late", True, 1, -120),
        late(-1500),
        "worse",
        state("late", True, 2, -1500),
    ),
    "late-worse-across-zero": (
        state("late", True, 1, 200),
        late(200 - WORSE_BY_S),
        "worse",
        state("late", True, 2, 200 - WORSE_BY_S),
    ),
    "gap-worse-by-exactly-the-threshold": (
        state("gap", True, 1, 1500),
        gap(1500 - WORSE_BY_S),
        "worse",
        state("gap", True, 2, 1500 - WORSE_BY_S),
    ),
    "gap-worse-by-one-second-less": (
        state("gap", True, 1, 1500),
        gap(1500 - WORSE_BY_S + 1),
        None,
        state("gap", True, 1, 1500),
    ),
    "worse-from-the-second-message": (
        state("late", True, 2, -500),
        late(-800),
        "worse",
        state("late", True, 3, -800),
    ),
    # Late to gap is an improvement: no message, only the status changes.
    "late-to-gap": (
        state("late", True, 1, -120),
        gap(900),
        None,
        state("gap", True, 1, -120),
    ),
    "late-to-gap-after-two-messages": (
        state("late", True, 2, -400),
        gap(650),
        None,
        state("gap", True, 2, -400),
    ),
    # Recovery: only after RECOVERY_LOOKS ok looks in a row, so a train that jitters between made
    # and missed does not send a message each time.
    "first-ok-look-after-a-problem-says-nothing": (
        state("late", True, 1, -120),
        ok(900),
        None,
        state("ok", True, 1, -120, ok_looks=1),
    ),
    "gap-problem-then-the-first-ok-look": (
        state("gap", True, 1, 900),
        ok(1000),
        None,
        state("ok", True, 1, 900, ok_looks=1),
    ),
    "ok-looks-are-counted": (
        state("ok", True, 1, -120, ok_looks=2),
        ok(900),
        None,
        state("ok", True, 1, -120, ok_looks=3),
    ),
    "the-last-ok-look-recovers": (
        state("ok", True, 1, -120, ok_looks=RECOVERY_LOOKS - 1),
        ok(900),
        "recovered",
        state("ok", False, 1, -120),
    ),
    "gap-problem-recovers-on-the-last-ok-look": (
        state("ok", True, 1, 900, ok_looks=RECOVERY_LOOKS - 1),
        ok(1000),
        "recovered",
        state("ok", False, 1, 900),
    ),
    "recovered-keeps-the-count": (
        state("ok", True, 2, -700, ok_looks=RECOVERY_LOOKS - 1),
        ok(900),
        "recovered",
        state("ok", False, 2, -700),
    ),
    # A look that is a problem again starts the count of ok looks over.
    "a-problem-look-resets-the-ok-looks-late": (
        state("ok", True, 1, -120, ok_looks=RECOVERY_LOOKS - 1),
        late(-120),
        None,
        state("late", True, 1, -120),
    ),
    "a-problem-look-resets-the-ok-looks-gap": (
        state("ok", True, 1, 900, ok_looks=2),
        gap(900),
        None,
        state("gap", True, 1, 900),
    ),
    "a-worse-look-sends-and-resets-the-ok-looks": (
        state("ok", True, 1, -120, ok_looks=2),
        late(-120 - WORSE_BY_S),
        "worse",
        state("late", True, 2, -120 - WORSE_BY_S),
    ),
    # Unknown neither counts as an ok look nor breaks the run.
    "unknown-keeps-the-ok-looks": (
        state("ok", True, 1, -120, ok_looks=2),
        unknown(),
        None,
        state("ok", True, 1, -120, ok_looks=2),
    ),
    # Nothing outstanding and ok: nothing to say, the status is still stored.
    "none-and-ok": (None, ok(900), None, state("ok")),
    "ok-and-ok": (state("ok"), ok(900), None, state("ok")),
    "ok-and-ok-after-a-recovery": (
        state("ok", False, 1, -120),
        ok(900),
        None,
        state("ok", False, 1, -120),
    ),
    # The count cap: problem and worse stop at MAX_PROBLEM_MESSAGES, recovered does not.
    "third-problem-goes": (
        state("ok", False, MAX_PROBLEM_MESSAGES - 1, -100),
        late(-500),
        "problem",
        state("late", True, MAX_PROBLEM_MESSAGES, -500),
    ),
    "fourth-problem-does-not-late": (
        state("ok", False, MAX_PROBLEM_MESSAGES, -100),
        late(-500),
        None,
        state("late", False, MAX_PROBLEM_MESSAGES, -100),
    ),
    "fourth-problem-does-not-gap": (
        state("ok", False, MAX_PROBLEM_MESSAGES, -100),
        gap(800),
        None,
        state("gap", False, MAX_PROBLEM_MESSAGES, -100),
    ),
    "problem-with-a-count-above-the-cap": (
        state("ok", False, MAX_PROBLEM_MESSAGES + 2, 50),
        late(-500),
        None,
        state("late", False, MAX_PROBLEM_MESSAGES + 2, 50),
    ),
    "third-worse-goes": (
        state("late", True, MAX_PROBLEM_MESSAGES - 1, -100),
        late(-100 - WORSE_BY_S),
        "worse",
        state("late", True, MAX_PROBLEM_MESSAGES, -100 - WORSE_BY_S),
    ),
    "fourth-worse-does-not-by-slack": (
        state("late", True, MAX_PROBLEM_MESSAGES, -100),
        late(-2000),
        None,
        state("late", True, MAX_PROBLEM_MESSAGES, -100),
    ),
    "fourth-worse-does-not-by-gap-to-late": (
        state("gap", True, MAX_PROBLEM_MESSAGES, 900),
        late(-30),
        None,
        state("late", True, MAX_PROBLEM_MESSAGES, 900),
    ),
    "recovered-is-sent-after-the-cap": (
        state("ok", True, MAX_PROBLEM_MESSAGES, -100, ok_looks=RECOVERY_LOOKS - 1),
        ok(900),
        "recovered",
        state("ok", False, MAX_PROBLEM_MESSAGES, -100),
    ),
    "nothing-outstanding-after-a-capped-problem-and-ok": (
        state("late", False, MAX_PROBLEM_MESSAGES, -100),
        ok(900),
        None,
        state("ok", False, MAX_PROBLEM_MESSAGES, -100),
    ),
    # No problem message outstanding, below the cap: a problem sends (the rule is read on
    # sent_problem alone, not on the stored status).
    "no-outstanding-problem-with-a-late-status": (
        state("late", False, 1, -100),
        late(-100),
        "problem",
        state("late", True, 2, -100),
    ),
    "no-outstanding-problem-with-a-gap-status": (
        state("gap", False, 0, None),
        gap(900),
        "problem",
        state("gap", True, 1, 900),
    ),
}


@pytest.mark.parametrize(
    ("previous", "verdict", "kind", "expected_state"),
    list(TRANSITIONS.values()),
    ids=list(TRANSITIONS),
)
def test_transition(previous, verdict, kind, expected_state):
    before = None if previous is None else dataclasses.replace(previous)
    decision = decide(previous, verdict)
    assert isinstance(decision, Decision)
    assert decision.kind == kind
    assert decision.state == expected_state
    # The input is never changed, and a changed state is a new object.
    assert previous == before
    if previous is not None and decision.state != previous:
        assert decision.state is not previous


def test_decision_is_comparable_to_a_decision_of_the_same_content():
    assert decide(None, late(-120)) == Decision(kind="problem", state=state("late", True, 1, -120))
    assert decide(None, unknown()) == Decision(kind=None, state=None)


def test_a_state_that_changes_is_a_new_object_and_leaves_the_old_one_alone():
    previous = state("gap", True, 1, 900)
    decision = decide(previous, late(-30))
    assert decision.state is not previous
    assert previous == state("gap", True, 1, 900)
    # Without a message the state changes too (the status), and it is again a new object.
    previous = state("late", True, 1, -120)
    decision = decide(previous, gap(900))
    assert decision.kind is None
    assert decision.state is not previous
    assert previous == state("late", True, 1, -120)


def test_the_states_are_frozen():
    previous = state("late", True, 1, -120)
    with pytest.raises(dataclasses.FrozenInstanceError):
        previous.sent_count = 2  # type: ignore[misc]
    decision = decide(previous, late(-500))
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.state.sent_count = 99  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.kind = None  # type: ignore[misc]


def test_deciding_twice_on_the_same_input_gives_the_same_answer():
    previous = state("late", True, 1, -120)
    verdict = late(-500)
    assert decide(previous, verdict) == decide(previous, verdict)


# --- decide: a day in sequence -----------------------------------------------------------------


def run_day(verdicts: list[Verdict], previous: NotifyState | None = None):
    """Feed verdicts one after the other, as the watcher does; returns every decision."""
    decisions = []
    for verdict in verdicts:
        decision = decide(previous, verdict)
        decisions.append(decision)
        previous = decision.state
    return decisions


def test_a_problem_that_stays_sends_one_message_for_the_whole_morning():
    decisions = run_day([late(-120)] * 20)
    assert [d.kind for d in decisions] == ["problem"] + [None] * 19
    assert decisions[-1].state == state("late", True, 1, -120)


def test_worse_is_measured_from_the_last_message_not_from_the_last_look():
    decisions = run_day([late(-120), late(-400), late(-420), late(-719), late(-720)])
    assert [d.kind for d in decisions] == ["problem", None, "worse", None, "worse"]
    assert decisions[1].state == state("late", True, 1, -120)
    assert decisions[2].state == state("late", True, 2, -420)
    assert decisions[3].state == state("late", True, 2, -420)
    assert decisions[4].state == state("late", True, 3, -720)


def test_an_improvement_does_not_lower_the_bar_for_the_next_worse():
    # A better look sends nothing and does not raise last_sent_slack_s: the next "worse" is
    # measured from the last message (-120), so -419 is not enough and -420 is.
    decisions = run_day([late(-120), late(200), late(-419), late(-420)])
    assert [d.kind for d in decisions] == ["problem", None, None, "worse"]
    assert decisions[1].state == state("late", True, 1, -120)
    assert decisions[2].state == state("late", True, 1, -120)
    assert decisions[3].state == state("late", True, 2, -420)


def test_unknown_in_the_middle_changes_nothing():
    decisions = run_day(
        [late(-120), unknown(), late(-120), unknown(), unknown(), *[ok()] * RECOVERY_LOOKS]
    )
    assert [d.kind for d in decisions] == [
        "problem",
        *[None] * 4,
        *[None] * (RECOVERY_LOOKS - 1),
        "recovered",
    ]
    assert decisions[1].state == state("late", True, 1, -120)
    assert decisions[3].state == state("late", True, 1, -120)
    assert decisions[5].state == state("ok", True, 1, -120, ok_looks=1)
    assert decisions[-1].state == state("ok", False, 1, -120)


def test_gap_then_unknown_then_late_is_still_worse():
    decisions = run_day([gap(900), unknown(), late(850)])
    assert [d.kind for d in decisions] == ["problem", None, "worse"]
    assert decisions[2].state == state("late", True, 2, 850)


def test_a_day_that_is_only_unknown_never_stores_anything():
    decisions = run_day([unknown()] * 5)
    assert [d.kind for d in decisions] == [None] * 5
    assert all(d.state is None for d in decisions)


def test_late_then_gap_then_late_again_is_worse_on_the_way_back():
    # Read literally, gap -> late is "worse" whatever the slack, so a flapping commute can use
    # up the count (the cap is what bounds it).
    decisions = run_day([late(-120), gap(900), late(-100)])
    assert [d.kind for d in decisions] == ["problem", None, "worse"]
    assert decisions[1].state == state("gap", True, 1, -120)
    assert decisions[2].state == state("late", True, 2, -100)


SETTLED = [ok()] * RECOVERY_LOOKS  # enough ok looks in a row to recover


def test_three_problems_then_silence_but_the_recovery_still_goes():
    decisions = run_day(
        [late(-100), *SETTLED, late(-200), *SETTLED, gap(700), *SETTLED, late(-500), gap(800)]
    )
    kinds = [d.kind for d in decisions]
    quiet = [None] * (RECOVERY_LOOKS - 1)
    assert kinds == [
        "problem", *quiet, "recovered",
        "problem", *quiet, "recovered",
        "problem", *quiet, "recovered",
        None,
        None,
    ]  # fmt: skip
    n = RECOVERY_LOOKS + 1  # looks in one problem and its recovery
    assert decisions[0].state == state("late", True, 1, -100)
    assert decisions[n - 1].state == state("ok", False, 1, -100)
    assert decisions[n].state == state("late", True, 2, -200)
    assert decisions[2 * n].state == state("gap", True, 3, 700)
    assert decisions[3 * n - 1].state == state("ok", False, 3, 700)
    assert decisions[-2].state == state("late", False, 3, 700)
    assert decisions[-1].state == state("gap", False, 3, 700)
    # Back to normal: nothing outstanding, so nothing to say, and still no problem message.
    more = run_day([ok(), late(-900)], previous=decisions[-1].state)
    assert [d.kind for d in more] == [None, None]
    assert more[1].state == state("late", False, 3, 700)


def test_the_cap_holds_for_worse_and_recovery_comes_after_it():
    decisions = run_day([late(-100), late(-400), late(-700), late(-1000), late(-5000), *SETTLED])
    assert [d.kind for d in decisions] == [
        "problem",
        "worse",
        "worse",
        None,
        None,
        *[None] * (RECOVERY_LOOKS - 1),
        "recovered",
    ]
    assert decisions[2].state == state("late", True, 3, -700)
    assert decisions[3].state == state("late", True, 3, -700)
    assert decisions[4].state == state("late", True, 3, -700)
    assert decisions[-1].state == state("ok", False, 3, -700)


def test_the_cap_counts_problem_and_worse_messages_together():
    decisions = run_day([late(-100), late(-500), *SETTLED, late(-300), late(-900), late(-2000)])
    assert [d.kind for d in decisions] == [
        "problem",
        "worse",
        *[None] * (RECOVERY_LOOKS - 1),
        "recovered",
        "problem",
        None,
        None,
    ]
    # problem (1), worse (2), recovered, problem (3): the count is 3, so no more can go.
    assert decisions[-3].state == state("late", True, 3, -300)
    assert decisions[-1].state == state("late", True, 3, -300)


def test_a_new_local_date_starts_again_from_nothing():
    # The watcher passes None on a new date; decide must then behave like a first look.
    day_one = run_day([late(-100), late(-500), late(-900)])
    assert day_one[-1].state.sent_count == 3
    day_two = run_day([late(-100)], previous=None)
    assert day_two[0].kind == "problem"
    assert day_two[0].state == state("late", True, 1, -100)


# --- format_message ----------------------------------------------------------------------------

NAME = "Morning Commute"


def message(
    verdict: Verdict,
    kind: str,
    *,
    name: str = NAME,
    leave_by: int | None = None,
    tz=NEW_YORK,
) -> str:
    return format_message(name, verdict, kind, leave_by, tz)


def late_at(arrival: int, slack_s: int = -420) -> Verdict:
    return make_verdict("late", slack_s, arrival=arrival)


def test_late_problem_names_the_commute_the_arrival_and_the_minutes_late():
    text = message(late(-420), "problem")
    assert NAME in text
    assert "8:50 AM" in text
    assert re.search(r"\b7 min late", text)
    assert "-7" not in text


@pytest.mark.parametrize("minutes", [1, 2, 7, 15, 45, 75])
def test_late_slack_negative_says_n_min_late(minutes):
    text = message(late(-minutes * 60), "problem")
    assert re.search(rf"\b{minutes} min late", text)
    assert f"-{minutes}" not in text


@pytest.mark.parametrize("minutes", [1, 2, 4, 9])
def test_late_slack_positive_but_below_the_margin_says_the_minutes_left(minutes):
    text = message(late(minutes * 60), "problem")
    assert NAME in text
    assert "8:50 AM" in text
    assert re.search(rf"\b{minutes} min", text)
    assert "min late" not in text


def test_late_problem_with_leave_by_says_to_leave_by_that_time():
    text = message(late(-420), "problem", leave_by=LEAVE_BY)
    assert "leave by" in text.lower()
    assert "8:22 AM" in text
    assert "8:50 AM" in text
    assert re.search(r"\b7 min late", text)


def test_late_problem_without_leave_by_does_not_talk_about_leaving():
    text = message(late(-420), "problem")
    assert "leave by" not in text.lower()
    assert "8:22 AM" not in text


def test_late_problem_with_positive_slack_and_leave_by():
    text = message(late(240), "problem", leave_by=LEAVE_BY)
    assert re.search(r"\b4 min", text)
    assert "leave by" in text.lower()
    assert "8:22 AM" in text


def test_the_leave_by_time_is_rendered_in_the_given_zone():
    text = message(late(-420), "problem", leave_by=local(2026, 7, 15, 7, 5))
    assert "7:05 AM" in text


def test_worse_late_has_the_same_facts_as_a_problem():
    text = message(late(-900), "worse", leave_by=LEAVE_BY)
    assert NAME in text
    assert "8:50 AM" in text
    assert re.search(r"\b15 min late", text)
    assert "leave by" in text.lower()
    assert "8:22 AM" in text


def test_worse_late_without_leave_by_and_with_positive_slack():
    text = message(late(180), "worse")
    assert re.search(r"\b3 min", text)
    assert "min late" not in text
    assert "leave by" not in text.lower()


def test_gap_problem_names_the_wait_at_the_gap_leg():
    # The gap is at leg 3 (14 minutes); leg 1 waited 3 minutes and must not be the one named.
    text = message(gap(), "problem")
    assert NAME in text
    assert re.search(r"\b14 min", text)
    assert not re.search(r"\b3 min", text)


def test_gap_problem_follows_gap_leg_whichever_leg_it_is():
    verdict = make_verdict("gap", 900, gap_leg=1, waits=(0, 11 * 60, 0, 2 * 60))
    text = message(verdict, "problem")
    assert re.search(r"\b11 min", text)
    assert not re.search(r"\b2 min", text)


def test_gap_worse_names_the_wait_too():
    text = message(gap(), "worse")
    assert NAME in text
    assert re.search(r"\b14 min", text)


def test_gap_message_does_not_say_late_in_minutes():
    text = message(gap(), "problem")
    assert "min late" not in text


def test_late_wins_over_gap_in_the_wording_when_both_hold():
    verdict = make_verdict("late", -420, gap_leg=3)
    text = message(verdict, "problem")
    assert re.search(r"\b7 min late", text)
    assert "8:50 AM" in text


def test_recovered_names_the_commute_and_says_it_is_back_to_normal():
    text = message(ok(), "recovered")
    assert NAME in text
    assert "normal" in text.lower()


def test_recovered_does_not_need_a_leave_by():
    text = message(ok(), "recovered", leave_by=LEAVE_BY)
    assert NAME in text
    assert "normal" in text.lower()


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        pytest.param((2026, 1, 15, 8, 50), "8:50 AM", id="winter-morning"),
        pytest.param((2026, 7, 15, 8, 50), "8:50 AM", id="summer-morning"),
        pytest.param((2026, 1, 15, 12, 5), "12:05 PM", id="winter-just-after-noon"),
        pytest.param((2026, 7, 15, 12, 5), "12:05 PM", id="summer-just-after-noon"),
        pytest.param((2026, 1, 15, 0, 5), "12:05 AM", id="winter-just-after-midnight"),
        pytest.param((2026, 7, 15, 0, 5), "12:05 AM", id="summer-just-after-midnight"),
        pytest.param((2026, 1, 15, 9, 5), "9:05 AM", id="minutes-are-padded-hours-are-not"),
        pytest.param((2026, 7, 15, 13, 7), "1:07 PM", id="afternoon"),
        pytest.param((2026, 1, 15, 23, 59), "11:59 PM", id="last-minute-of-the-day"),
        pytest.param((2026, 3, 8, 7, 30), "7:30 AM", id="morning-of-spring-forward"),
        pytest.param((2026, 11, 1, 7, 30), "7:30 AM", id="morning-of-fall-back"),
        pytest.param((2026, 3, 8, 3, 30), "3:30 AM", id="just-after-the-spring-gap"),
    ],
)
def test_arrival_time_reads_like_8_50_am_in_new_york(when, expected):
    text = message(late_at(local(*when)), "problem")
    assert expected in text
    assert "AM" in text or "PM" in text


def test_a_leading_zero_is_never_written():
    text = message(late_at(local(2026, 1, 15, 9, 5)), "problem")
    assert "9:05 AM" in text
    assert "09:05" not in text


def test_the_same_instant_reads_differently_in_another_zone():
    # 8:50 AM in New York in winter is 13:50 UTC and 19:20 in India.
    arrival = local(2026, 1, 15, 8, 50)
    assert "1:50 PM" in message(late_at(arrival), "problem", tz=ZoneInfo("UTC"))
    assert "7:20 PM" in message(late_at(arrival), "problem", tz=ZoneInfo("Asia/Kolkata"))
    assert "8:50 AM" in message(late_at(arrival), "problem", tz=NEW_YORK)


def test_winter_and_summer_instants_that_are_the_same_utc_clock_differ_in_new_york():
    # 12:50 UTC is 7:50 AM in January (UTC-5) and 8:50 AM in July (UTC-4).
    winter = int(datetime(2026, 1, 15, 12, 50, tzinfo=ZoneInfo("UTC")).timestamp())
    summer = int(datetime(2026, 7, 15, 12, 50, tzinfo=ZoneInfo("UTC")).timestamp())
    assert "7:50 AM" in message(late_at(winter), "problem")
    assert "8:50 AM" in message(late_at(summer), "problem")


def test_the_leave_by_time_also_follows_dst():
    winter = message(late(-420), "problem", leave_by=local(2026, 1, 15, 12, 5))
    summer = message(late(-420), "problem", leave_by=local(2026, 7, 15, 0, 5))
    assert "12:05 PM" in winter
    assert "12:05 AM" in summer


def test_a_short_name_appears_as_it_is():
    for kind, verdict in [("problem", late(-420)), ("problem", gap()), ("recovered", ok())]:
        assert "Work run" in message(verdict, kind, name="Work run")


def test_an_ascii_name_with_punctuation_is_kept():
    text = message(late(-420), "problem", name="Mom's place (Tue/Thu)")
    assert "Mom's place (Tue/Thu)" in text


COMBINATIONS = {
    "late-negative-with-leave-by": ("problem", late(-4500), LEAVE_BY),
    "late-negative": ("problem", late(-420), None),
    "late-positive": ("problem", late(240), None),
    "late-positive-with-leave-by": ("worse", late(240), LEAVE_BY),
    "late-and-gap": ("worse", make_verdict("late", -420, gap_leg=3), LEAVE_BY),
    "gap-problem": ("problem", gap(), None),
    "gap-worse": ("worse", gap(), None),
    "gap-long-wait": (
        "problem",
        make_verdict("gap", 900, gap_leg=3, waits=(0, 0, 0, 125 * 60)),
        None,
    ),
    "recovered": ("recovered", ok(), None),
}

LONG = "Very long commute name " * 40
ACCENTED = f"Café \U0001f687 Work — Home ☃ {LONG}"


@pytest.mark.parametrize("length", [0, 1, 20, 60, 100, 130, 159, 160, 161, 200, 1000])
@pytest.mark.parametrize("combination", list(COMBINATIONS))
def test_a_message_is_ascii_and_at_most_160_characters_for_any_name_length(length, combination):
    kind, verdict, leave_by = COMBINATIONS[combination]
    name = ("Commute " * 200)[:length]
    text = message(verdict, kind, name=name, leave_by=leave_by)
    assert text.isascii()
    assert 0 < len(text) <= 160


@pytest.mark.parametrize("combination", list(COMBINATIONS))
def test_a_long_name_is_cut_and_the_facts_survive(combination):
    kind, verdict, leave_by = COMBINATIONS[combination]
    text = message(verdict, kind, name=LONG, leave_by=leave_by)
    assert len(text) <= 160
    assert LONG not in text
    assert "Very long" in text
    if kind == "recovered":
        assert "normal" in text.lower()
    elif verdict.status == "gap":
        assert re.search(r"\b(14|125) min", text)
    else:
        assert "8:50 AM" in text
        if verdict.slack_s < 0:
            assert re.search(r"\b(7|75) min late", text)
        if leave_by is not None:
            assert "8:22 AM" in text


@pytest.mark.parametrize("combination", list(COMBINATIONS))
def test_non_ascii_in_the_name_is_dropped_and_the_message_stays_valid(combination):
    kind, verdict, leave_by = COMBINATIONS[combination]
    text = message(verdict, kind, name=ACCENTED, leave_by=leave_by)
    assert text.isascii()
    assert len(text) <= 160
    assert "Caf" in text
    assert "é" not in text
    assert "—" not in text


@pytest.mark.parametrize("kind", ["problem", "worse"])
def test_accents_emoji_and_an_em_dash_are_dropped_not_replaced_when_the_name_is_short(kind):
    name = "Café \U0001f687 Work — Home"
    text = message(late(-420), kind, name=name)
    assert text.isascii()
    assert "Caf" in text
    assert "Work" in text
    assert "Home" in text
    assert "?" not in text
    assert "\\u" not in text and "\\x" not in text


def test_a_name_is_cut_after_non_ascii_is_dropped_not_before():
    name = "é" * 400 + "Work"
    text = message(late(-420), "problem", name=name)
    assert text.isascii()
    assert len(text) <= 160
    assert "Work" in text


def test_a_name_longer_than_the_message_still_leaves_room_for_the_facts_in_the_worst_case():
    verdict = make_verdict("late", -125 * 60, arrival=local(2026, 7, 15, 12, 59))
    text = message(verdict, "worse", name="x" * 5000, leave_by=local(2026, 7, 15, 11, 59))
    assert text.isascii()
    assert len(text) <= 160
    assert "12:59 PM" in text
    assert re.search(r"\b125 min late", text)
    assert "11:59 AM" in text


@pytest.mark.parametrize("name", ["", "   ", "\n\t ", "é\U0001f687—", " — ", "—"])
@pytest.mark.parametrize("combination", list(COMBINATIONS))
def test_an_empty_name_after_stripping_does_not_crash(name, combination):
    kind, verdict, leave_by = COMBINATIONS[combination]
    text = message(verdict, kind, name=name, leave_by=leave_by)
    assert text.isascii()
    assert 0 < len(text) <= 160
    if kind == "recovered":
        assert "normal" in text.lower()
    elif verdict.status == "late":
        assert "8:50 AM" in text
    else:
        assert re.search(r"\b(14|125) min", text)


def test_surrounding_whitespace_in_the_name_is_harmless():
    text = message(late(-420), "problem", name="  Work  ")
    assert "Work" in text


def test_format_message_does_not_mutate_or_depend_on_the_clock():
    verdict = late(-420)
    first = message(verdict, "problem", leave_by=LEAVE_BY)
    second = message(verdict, "problem", leave_by=LEAVE_BY)
    assert first == second
    assert verdict == late(-420)


# --- TwilioNotifier ----------------------------------------------------------------------------

SID = "AC0123456789abcdef0123456789abcdef"
TOKEN = "tok_S3cr3t_DISTINCTIVE_9f8e7d6c"
FROM = "+15557654321"
TO = "+15551234567"
URL = f"https://api.twilio.com/2010-04-01/Accounts/{SID}/Messages.json"


def twilio(handler, *, token: str = TOKEN):
    """A notifier on a mock transport; also returns the list the handler's requests land in."""
    requests: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(recording))
    return TwilioNotifier(SID, token, FROM, client=client), requests


def accepted(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(201, json={"sid": "SM123", "status": "queued"})


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_a_send_posts_a_form_to_the_messages_endpoint():
    notifier, requests = twilio(accepted)
    assert notifier.send(TO, "Hello there") is None
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == URL
    assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
    form = parse_qs(request.content.decode(), keep_blank_values=True)
    assert form == {"To": [TO], "From": [FROM], "Body": ["Hello there"]}


def test_a_send_uses_basic_auth_with_the_sid_and_the_token():
    notifier, requests = twilio(accepted)
    notifier.send(TO, "Hello")
    assert requests[0].headers["authorization"] == basic(SID, TOKEN)


def test_the_form_survives_plus_signs_ampersands_and_percent():
    body = "Late: 7 min & more = 100% + stuff\nnext line"
    notifier, requests = twilio(accepted)
    notifier.send(TO, body)
    form = parse_qs(requests[0].content.decode())
    assert form["To"] == [TO]
    assert form["Body"] == [body]


def test_a_message_built_by_format_message_goes_through_unchanged():
    body = format_message(NAME, late(-420), "problem", LEAVE_BY, NEW_YORK)
    notifier, requests = twilio(accepted)
    notifier.send(TO, body)
    assert parse_qs(requests[0].content.decode())["Body"] == [body]


def test_two_sends_make_two_requests():
    notifier, requests = twilio(accepted)
    notifier.send(TO, "one")
    notifier.send("+15559998888", "two")
    assert [parse_qs(r.content.decode())["Body"] for r in requests] == [["one"], ["two"]]
    assert parse_qs(requests[1].content.decode())["To"] == ["+15559998888"]


@pytest.mark.parametrize("status", [200, 201, 202])
def test_any_2xx_answer_is_a_success(status):
    notifier, _ = twilio(lambda _r: httpx.Response(status, json={"sid": "SM1"}))
    notifier.send(TO, "ok")


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404, 429, 500, 502, 503])
def test_a_non_2xx_answer_raises_notify_error_with_the_status_code(status):
    body = {"code": 21211, "message": "The 'To' number is not a valid phone number"}
    notifier, requests = twilio(lambda _r: httpx.Response(status, json=body))
    with pytest.raises(NotifyError) as excinfo:
        notifier.send(TO, "hi")
    assert str(status) in str(excinfo.value)
    assert len(requests) == 1


def test_an_answer_with_no_body_still_raises_notify_error():
    notifier, _ = twilio(lambda _r: httpx.Response(500))
    with pytest.raises(NotifyError, match="500"):
        notifier.send(TO, "hi")


def test_an_answer_that_is_not_json_still_raises_notify_error():
    notifier, _ = twilio(lambda _r: httpx.Response(400, text="<html>bad request</html>"))
    with pytest.raises(NotifyError, match="400"):
        notifier.send(TO, "hi")


def raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def raise_read_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


def raise_connect_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("timed out", request=request)


def raise_protocol_error(request: httpx.Request) -> httpx.Response:
    raise httpx.RemoteProtocolError("server disconnected", request=request)


@pytest.mark.parametrize(
    "handler",
    [raise_connect_error, raise_read_timeout, raise_connect_timeout, raise_protocol_error],
)
def test_a_transport_error_raises_notify_error(handler):
    notifier, _ = twilio(handler)
    with pytest.raises(NotifyError) as excinfo:
        notifier.send(TO, "hi")
    assert str(excinfo.value)
    assert TOKEN not in str(excinfo.value)


def assert_no_secret(error: BaseException) -> None:
    secret_forms = [TOKEN, base64.b64encode(f"{SID}:{TOKEN}".encode()).decode()]
    for text in (str(error), repr(error), " ".join(str(a) for a in error.args)):
        for secret in secret_forms:
            assert secret not in text


@pytest.mark.parametrize("status", [400, 401, 500])
def test_the_error_never_contains_the_token(status):
    notifier, _ = twilio(lambda _r: httpx.Response(status, json={"message": "nope"}))
    with pytest.raises(NotifyError) as excinfo:
        notifier.send(TO, "hi")
    assert_no_secret(excinfo.value)


def test_the_error_never_contains_the_token_even_when_the_answer_echoes_it():
    echo = {"message": f"bad credentials {TOKEN}", "detail": basic(SID, TOKEN)}
    notifier, _ = twilio(lambda _r: httpx.Response(401, json=echo))
    with pytest.raises(NotifyError) as excinfo:
        notifier.send(TO, "hi")
    assert "401" in str(excinfo.value)
    assert_no_secret(excinfo.value)


def test_the_error_never_contains_the_token_even_when_the_transport_error_mentions_it():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect, auth was {TOKEN}", request=request)

    notifier, _ = twilio(handler)
    with pytest.raises(NotifyError) as excinfo:
        notifier.send(TO, "hi")
    assert_no_secret(excinfo.value)


def test_a_failed_send_does_not_log_the_token(caplog):
    caplog.set_level(logging.DEBUG)
    notifier, _ = twilio(lambda _r: httpx.Response(401, json={"message": TOKEN}))
    with pytest.raises(NotifyError):
        notifier.send(TO, "hi")
    assert TOKEN not in caplog.text


def test_a_notifier_is_usable_again_after_a_failure():
    answers = iter([httpx.Response(500), httpx.Response(201, json={"sid": "SM1"})])
    notifier, requests = twilio(lambda _r: next(answers))
    with pytest.raises(NotifyError):
        notifier.send(TO, "first")
    notifier.send(TO, "second")
    assert len(requests) == 2


def test_it_can_be_built_without_a_client_and_without_touching_the_network(monkeypatch):
    def no_network(*_args, **_kwargs):
        raise AssertionError("the network was used")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    notifier = TwilioNotifier(SID, TOKEN, FROM)
    assert isinstance(notifier, TwilioNotifier)


def test_the_client_is_keyword_only():
    client = httpx.Client(transport=httpx.MockTransport(accepted))
    with pytest.raises(TypeError):
        TwilioNotifier(SID, TOKEN, FROM, client)  # type: ignore[misc]


def test_the_notifier_does_not_show_the_token_when_printed():
    notifier = TwilioNotifier(SID, TOKEN, FROM)
    assert TOKEN not in repr(notifier)
    assert TOKEN not in str(notifier)


# --- LogNotifier -------------------------------------------------------------------------------


def test_log_notifier_logs_the_message_and_does_not_raise(caplog):
    caplog.set_level(logging.DEBUG)
    result = LogNotifier().send(TO, "Your code is 123456")
    assert result is None
    assert caplog.records
    assert "Your code is 123456" in caplog.text
    assert not any(record.exc_info for record in caplog.records)
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_log_notifier_can_send_many_messages(caplog):
    caplog.set_level(logging.DEBUG)
    notifier = LogNotifier()
    notifier.send(TO, "first message")
    notifier.send("+15559998888", "second message")
    assert "first message" in caplog.text
    assert "second message" in caplog.text


def test_log_notifier_accepts_an_empty_body_and_non_ascii(caplog):
    caplog.set_level(logging.DEBUG)
    notifier = LogNotifier()
    notifier.send(TO, "")
    notifier.send(TO, "Café \U0001f687")


def test_log_notifier_does_not_log_secrets(caplog, monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TOKEN)
    caplog.set_level(logging.DEBUG)
    LogNotifier().send(TO, "hello")
    assert TOKEN not in caplog.text


# --- decide: a connection on the edge ----------------------------------------------------------


def test_recovery_comes_on_the_last_of_the_ok_looks_and_not_before():
    decisions = run_day([late(-120), *[ok()] * RECOVERY_LOOKS])
    assert [d.kind for d in decisions] == ["problem", *[None] * (RECOVERY_LOOKS - 1), "recovered"]
    assert decisions[-1].state == state("ok", False, 1, -120)


def test_a_verdict_that_flips_every_look_sends_one_message_not_one_per_flip():
    # A transfer that sits on the edge: the next train is made on one look and missed on the next
    # (design doc 15.6). It used to send "problem", "recovered", "problem", ... up to six messages.
    flips = [late(540), ok(900)] * 20
    decisions = run_day(flips)
    assert [d.kind for d in decisions if d.kind] == ["problem"]


def test_a_verdict_that_flips_every_look_never_recovers_until_it_settles():
    # Two ok looks, a late one that starts the count over, then four ok looks: recovered on the
    # fourth of them, and the fifth has nothing left to recover from.
    decisions = run_day([late(540), ok(900), late(540), *[ok(900)] * 5])
    assert [d.kind for d in decisions] == [
        "problem",
        None,
        None,
        None,
        None,
        None,
        "recovered",
        None,
    ]


def test_recovery_after_a_settled_spell_still_lets_a_new_problem_through():
    decisions = run_day([late(540), *[ok(900)] * RECOVERY_LOOKS, late(540)])
    assert [d.kind for d in decisions] == [
        "problem",
        *[None] * (RECOVERY_LOOKS - 1),
        "recovered",
        "problem",
    ]
