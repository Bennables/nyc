"""Helpers for the sign-in, account and phone tests (spec 15.8).

The real app is driven with TestClient. Google is never contacted: `app.auth.exchange_code` is
replaced to return an identity, and the SMS provider is replaced by a recording `FakeNotifier`.
Time cannot be controlled in the API, so the stored `phone_verification` rows are edited with SQL
against the throwaway schema to simulate an expired code or an hour gone by.

`app.auth` and `app.notify` are imported inside the functions that need them, so a missing
implementation fails the tests that need it rather than the collection of the whole module.
"""

from __future__ import annotations

import re
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any

import psycopg
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.main import create_app
from app.settings import Settings

PHONE = "+12125550123"
PHONE_B = "+16465550187"

SIX_DIGITS = re.compile(r"(?<!\d)\d{6}(?!\d)")


class FakeNotifier:
    """Records every (to, body) it is asked to send. Set `error` to make `send` raise it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.error: Exception | None = None

    def fail(self, message: str = "provider is down") -> None:
        from app.notify import NotifyError

        self.error = NotifyError(message)

    def recover(self) -> None:
        self.error = None

    def send(self, to: str, body: str) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append((to, body))


def code_in(body: str) -> str:
    """The one six digit number in an SMS text."""
    found = SIX_DIGITS.findall(body)
    assert len(found) == 1, f"expected exactly one six digit code in {body!r}"
    return found[0]


def other_code(code: str) -> str:
    """A six digit code that is not `code`."""
    return f"{(int(code) + 1) % 1_000_000:06d}"


def digits_of(text: str) -> str:
    return re.sub(r"\D", "", text)


def install_exchange(monkeypatch, sub: str, email: str) -> None:
    """Make the next Google callbacks sign in as (sub, email).

    The result is an `Identity` that can also be awaited, so the tests do not depend on whether
    the implementation calls `exchange_code` as a plain function or as a coroutine.
    """
    from app import auth

    def fake(*_args: Any, **_kwargs: Any):
        class AwaitableIdentity(auth.Identity):
            def __await__(self):
                return self
                yield  # makes this a generator, so `await identity` gives the identity back

        return AwaitableIdentity(sub, email)

    monkeypatch.setattr("app.auth.exchange_code", fake)


def install_failing_exchange(monkeypatch, exc: BaseException) -> None:
    def fake(*_args: Any, **_kwargs: Any):
        raise exc

    monkeypatch.setattr("app.auth.exchange_code", fake)


class Db:
    """Direct SQL on the throwaway schema, for what the API cannot show or change."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self.settings.database_url,
            options=f"-c search_path={self.settings.db_schema}",
            row_factory=dict_row,
            autocommit=True,
        )

    def rows(self, sql: str, params: tuple | list = ()) -> list[dict]:
        with self.connect() as conn:
            return conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | list = ()) -> dict | None:
        found = self.rows(sql, params)
        assert len(found) <= 1, f"expected at most one row from {sql!r}, got {len(found)}"
        return found[0] if found else None

    def execute(self, sql: str, params: tuple | list = ()) -> None:
        with self.connect() as conn:
            conn.execute(sql, params)

    def count(self, table: str, where: str, params: tuple | list = ()) -> int:
        row = self.one(f"SELECT count(*) AS n FROM {table} WHERE {where}", params)
        assert row is not None
        return row["n"]

    def user_by_sub(self, sub: str) -> dict | None:
        return self.one("SELECT * FROM app_user WHERE google_sub = %s", (sub,))

    def verification(self, user_id: int) -> dict | None:
        return self.one("SELECT * FROM phone_verification WHERE user_id = %s", (user_id,))

    def _is_timestamp(self, table: str, column: str) -> bool:
        row = self.one(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s AND column_name = %s",
            (self.settings.db_schema, table, column),
        )
        assert row is not None, f"{table}.{column} does not exist"
        return row["data_type"].startswith("timestamp")

    def set_in_seconds(self, user_id: int, column: str, seconds: float) -> None:
        """Set phone_verification.<column> to `seconds` from now (negative: in the past).

        Works whether the column is a timestamp or a number of epoch seconds.
        """
        if self._is_timestamp("phone_verification", column):
            value = "now() + make_interval(secs => %s)"
        else:
            value = "extract(epoch from now()) + %s"
        self.execute(
            f"UPDATE phone_verification SET {column} = {value} WHERE user_id = %s",
            (seconds, user_id),
        )

    def seconds_from_now(self, user_id: int, column: str) -> float:
        """How far phone_verification.<column> is from now, in seconds (positive: ahead)."""
        if self._is_timestamp("phone_verification", column):
            expr = f"extract(epoch from ({column} - now()))"
        else:
            expr = f"{column} - extract(epoch from now())"
        row = self.one(f"SELECT {expr} AS s FROM phone_verification WHERE user_id = %s", (user_id,))
        assert row is not None, "no phone_verification row"
        return float(row["s"])

    def delete_users(self, subs: list[str]) -> None:
        if subs:
            self.execute("DELETE FROM app_user WHERE google_sub = ANY(%s)", (subs,))

    def seed_commute_data(self, user_id: int) -> int:
        """Give a user a commute with legs, a notify_state row and a notification_log row."""
        from app import commute_repo

        stations = self.rows(
            "SELECT route_id, array_agg(station_id ORDER BY station_id) AS stations "
            "FROM subway_station_route GROUP BY route_id HAVING count(*) >= 2 "
            "ORDER BY route_id LIMIT 1"
        )[0]
        route, (first, second) = stations["route_id"], stations["stations"][:2]
        commute = {
            "name": "Work",
            "days": [1, 2, 3, 4, 5],
            "leave_time": "08:00",
            "arrive_by": "09:00",
            "start_walk_s": 300,
            "end_walk_s": 240,
            "margin_s": 600,
            "gap_s": 600,
            "active": True,
            "legs": [
                {
                    "kind": "ride",
                    "route_id": route,
                    "from_station_id": first,
                    "to_station_id": second,
                    "direction": "N",
                },
                {"kind": "walk", "walk_s": 120},
                {
                    "kind": "ride",
                    "route_id": route,
                    "from_station_id": second,
                    "to_station_id": first,
                    "direction": "S",
                },
            ],
        }
        with self.connect() as conn:
            commute_id = commute_repo.create_commute(conn, user_id, commute)
            conn.execute(
                "INSERT INTO notify_state (commute_id, service_date, status, sent_problem, "
                "sent_count, last_sent_slack_s) VALUES (%s, current_date, 'late', true, 1, 100)",
                (commute_id,),
            )
            conn.execute(
                "INSERT INTO notification_log (commute_id, service_date, kind, body, error) "
                "VALUES (%s, current_date, 'problem', 'late', NULL)",
                (commute_id,),
            )
        return commute_id

    def footprint(self, user_id: int) -> dict[str, int]:
        """How many rows of each per-user table belong to this user."""
        mine = "(SELECT id FROM commute WHERE user_id = %s)"
        return {
            "app_user": self.count("app_user", "id = %s", (user_id,)),
            "phone_verification": self.count("phone_verification", "user_id = %s", (user_id,)),
            "commute": self.count("commute", "user_id = %s", (user_id,)),
            "commute_leg": self.count("commute_leg", f"commute_id IN {mine}", (user_id,)),
            "notify_state": self.count("notify_state", f"commute_id IN {mine}", (user_id,)),
            "notification_log": self.count("notification_log", f"commute_id IN {mine}", (user_id,)),
        }


@dataclass
class User:
    """A signed-in user, driven through its own TestClient (so its own cookie jar)."""

    env: Env
    client: TestClient
    sub: str
    email: str
    id: int

    def me(self):
        return self.client.get("/api/me")

    def request_code(self, phone: str = PHONE):
        return self.client.post("/api/me/phone", json={"phone": phone})

    def verify(self, code: str, consent: Any = True):
        return self.client.post("/api/me/phone/verify", json={"code": code, "consent": consent})

    def latest_code(self, phone: str = PHONE) -> str:
        """The code in the last SMS sent to `phone`."""
        bodies = [body for to, body in self.env.notifier.sent if to == phone]
        assert bodies, f"no SMS was sent to {phone}"
        return code_in(bodies[-1])

    def ask_for_code(self, phone: str = PHONE) -> str:
        """Request a code (expecting 202) and return it."""
        response = self.request_code(phone)
        assert response.status_code == 202, response.text
        return self.latest_code(phone)

    def verified(self, phone: str = PHONE) -> None:
        """Run the whole phone flow with consent."""
        response = self.verify(self.ask_for_code(phone))
        assert response.status_code in (200, 204), response.text

    def wrong_tries(self, code: str, n: int) -> None:
        for _ in range(n):
            assert self.verify(other_code(code)).status_code == 400


class Env:
    """Builds apps and users for one test, and removes what it created."""

    def __init__(self, settings: Settings, monkeypatch) -> None:
        self.settings = settings.model_copy(
            update={
                "session_secret": "test-secret",
                "google_client_id": "id",
                "google_client_secret": "secret",
            }
        )
        self.monkeypatch = monkeypatch
        self.notifier = FakeNotifier()
        self.db = Db(settings)
        self._stack = ExitStack()
        self._subs: list[str] = []

    def new_client(self, **overrides: Any) -> TestClient:
        """A new TestClient on a new app (own cookie jar), sharing this test's notifier."""
        settings = self.settings.model_copy(update=overrides)
        app = create_app(settings, notifier=self.notifier)
        return self._stack.enter_context(TestClient(app))

    def fresh_identity(self) -> tuple[str, str]:
        tag = uuid.uuid4().hex[:12]
        sub = f"auth-test-{tag}"
        self._subs.append(sub)
        return sub, f"{tag}@example.test"

    def sign_in(self, client: TestClient, sub: str, email: str):
        """Run the Google callback as (sub, email) and return its (unfollowed) response."""
        if sub not in self._subs:
            self._subs.append(sub)
        install_exchange(self.monkeypatch, sub, email)
        return client.get(
            "/api/auth/google/callback",
            params={"code": "c", "state": "s"},
            follow_redirects=False,
        )

    def new_user(self, **client_overrides: Any) -> User:
        client = self.new_client(**client_overrides)
        sub, email = self.fresh_identity()
        response = self.sign_in(client, sub, email)
        assert response.status_code in (302, 303, 307), response.text
        me = client.get("/api/me")
        assert me.status_code == 200, me.text
        return User(self, client, sub, email, me.json()["id"])

    def verified_user(self, phone: str = PHONE) -> User:
        user = self.new_user()
        user.verified(phone)
        return user

    def close(self) -> None:
        self._stack.close()
        try:
            self.db.delete_users(self._subs)
        except psycopg.Error:
            pass  # the tables may not exist yet while the feature is being built


def cookie_header(client: TestClient) -> str:
    """The cookies a client holds, as a Cookie request header."""
    pairs = [f"{c.name}={c.value}" for c in client.cookies.jar]
    assert pairs, "the client holds no cookie"
    return "; ".join(pairs)
