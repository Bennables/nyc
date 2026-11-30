"""Deciding whether to send an SMS about a commute, how it reads, and sending it.

`decide` and `format_message` are pure. The message must be plain ASCII and no longer than 160
characters, so that it is one SMS segment: a single character outside the GSM alphabet would turn
it into a 70 character UCS-2 message, billed and delivered in pieces.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, tzinfo
from typing import Literal, Protocol

import httpx

from .commutes import Verdict
from .settings import Settings

log = logging.getLogger("app.notify")

# Problem and worse messages a commute may send on one local date, so a bad morning cannot flood.
MAX_PROBLEM_MESSAGES = 3
# How much less spare time than in the last message counts as worse.
WORSE_BY_S = 300
# Looks in a row that must be ok before "back to normal" is sent. The verdict is a step: a
# connection made by a second is ok, and missed by a second costs a whole headway, so a train that
# jitters around that edge flips the verdict at every look. Each flip would otherwise send a
# message. At the watcher's 30 s interval, four looks are two minutes.
RECOVERY_LOOKS = 4
SMS_MAX_CHARS = 160

Kind = Literal["problem", "worse", "recovered"]


@dataclass(frozen=True, slots=True)
class NotifyState:
    """What has been told about one commute on one local date."""

    status: str  # the status of the last look that was not unknown
    sent_problem: bool  # a problem message went out, and no recovery has followed it
    sent_count: int  # problem and worse messages sent so far
    last_sent_slack_s: int | None  # the slack in the last problem or worse message
    ok_looks: int = 0  # ok looks in a row since the last problem look, while a problem is open


@dataclass(frozen=True, slots=True)
class Decision:
    kind: Kind | None
    state: NotifyState | None


def decide(previous: NotifyState | None, verdict: Verdict) -> Decision:
    """What to tell the user about `verdict`, given what they have been told today."""
    if verdict.status == "unknown":
        return Decision(None, previous)
    base = previous or NotifyState(verdict.status, False, 0, None)

    if verdict.status == "ok":
        if not base.sent_problem:
            return Decision(None, replace(base, status="ok", ok_looks=0))
        looks = base.ok_looks + 1
        if looks >= RECOVERY_LOOKS:
            return Decision("recovered", replace(base, status="ok", sent_problem=False, ok_looks=0))
        return Decision(None, replace(base, status="ok", ok_looks=looks))

    # late or gap: a problem look, so any run of ok looks starts over
    quiet = Decision(None, replace(base, status=verdict.status, ok_looks=0))
    if base.sent_count >= MAX_PROBLEM_MESSAGES:
        return quiet
    if not base.sent_problem:
        kind: Kind = "problem"
    elif _worse(base, verdict):
        kind = "worse"
    else:
        return quiet
    sent = NotifyState(verdict.status, True, base.sent_count + 1, verdict.slack_s, 0)
    return Decision(kind, sent)


def _worse(state: NotifyState, verdict: Verdict) -> bool:
    if state.status == "gap" and verdict.status == "late":
        return True
    last, slack = state.last_sent_slack_s, verdict.slack_s
    return last is not None and slack is not None and last - slack >= WORSE_BY_S


def _clock_time(epoch: int, tz: tzinfo) -> str:
    local = datetime.fromtimestamp(epoch, tz)
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def _minutes(seconds: int) -> int:
    return (seconds + 30) // 60


def _facts(verdict: Verdict, kind: Kind, leave_by: int | None, tz: tzinfo) -> str:
    if kind == "recovered":
        return "back to normal."
    if verdict.status == "gap":
        wait = verdict.legs[verdict.gap_leg].wait_s if verdict.gap_leg is not None else 0
        return f"long wait, next train is {_minutes(wait)} min away."
    assert verdict.arrival is not None and verdict.slack_s is not None
    arrival = _clock_time(verdict.arrival, tz)
    if verdict.slack_s < 0:
        how = f"{max(1, _minutes(-verdict.slack_s))} min late"
    else:
        how = f"only {_minutes(verdict.slack_s)} min to spare"
    facts = f"delays. You'd arrive {arrival}, {how}."
    if leave_by is not None:
        facts += f" Leave by {_clock_time(leave_by, tz)}."
    return facts


def format_message(
    name: str, verdict: Verdict, kind: Kind, leave_by: int | None, tz: tzinfo
) -> str:
    """The text of a message: plain ASCII, at most 160 characters, with the facts always kept.

    A name too long for the room left is cut, after its non-ASCII characters are dropped.
    """
    facts = _facts(verdict, kind, leave_by, tz)
    clean = " ".join(name.encode("ascii", "ignore").decode().split()) or "Commute"
    room = SMS_MAX_CHARS - len(facts) - len(": ")
    return f"{clean[: max(room, 1)]}: {facts}"


class NotifyError(Exception):
    """A message could not be sent. Its text never holds a credential."""


class Notifier(Protocol):
    def send(self, to: str, body: str) -> None: ...


class LogNotifier:
    """Stands in for an SMS provider that is not set up: it only logs the message."""

    def send(self, to: str, body: str) -> None:
        log.info("SMS not configured; would send to ...%s: %s", to[-2:], body)


class TwilioNotifier:
    """Sends SMS through Twilio's REST API."""

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        from_number: str,
        *,
        client: httpx.Client | None = None,
    ):
        self._sid = account_sid
        self._auth = (account_sid, auth_token)
        self._from = from_number
        self._client = client or httpx.Client(timeout=10.0)

    def send(self, to: str, body: str) -> None:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self._sid}/Messages.json"
        try:
            response = self._client.post(
                url, data={"To": to, "From": self._from, "Body": body}, auth=self._auth
            )
        except httpx.HTTPError as e:
            # Not the exception text: it could hold the address or the credentials.
            raise NotifyError(f"could not reach Twilio ({type(e).__name__})") from None
        if not response.is_success:
            raise NotifyError(f"Twilio answered {response.status_code}")


def make_notifier(settings: Settings) -> Notifier:
    """Twilio when its three settings are all given, else a notifier that only logs."""
    if settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number:
        return TwilioNotifier(
            settings.twilio_account_sid, settings.twilio_auth_token, settings.twilio_from_number
        )
    return LogNotifier()
