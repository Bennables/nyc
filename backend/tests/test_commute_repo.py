"""Storing users and commutes (spec 15.7): the functions of app/commute_repo.py.

They run against the throwaway schema the `loaded_settings` fixture builds, which holds the
tables of migration 0003_commutes.sql. Nothing but commute_repo writes users, commutes and legs.
The two things it has no function for (a notification log row and a notify state row, which the
watcher writes) are inserted with plain SQL, using the column names of the spec.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import psycopg
import pytest

from app.db import make_pool

from .commute_helpers import (
    BEDFORD_L,
    COLUMBUS_CIRCLE,
    FOURTEENTH_ST_123,
    GRAND_CENTRAL_456,
    TIMES_SQ_7,
    TIMES_SQ_123,
    UNION_SQ_456,
    UNION_SQ_L,
    cores,
    ride_leg,
    walk_leg,
)

SCALARS = (
    "name",
    "days",
    "leave_time",
    "arrive_by",
    "start_walk_s",
    "end_walk_s",
    "margin_s",
    "gap_s",
    "active",
)


@pytest.fixture(scope="module")
def pool(loaded_settings):
    pool = make_pool(loaded_settings, max_size=4)
    yield pool
    pool.close()


@pytest.fixture
def repo():
    from app import commute_repo

    return commute_repo


@pytest.fixture
def conn(pool):
    with pool.connection() as c:
        yield c


@pytest.fixture
def make_user(repo, conn):
    """Makes users with a google sub of their own, and deletes them when the test ends."""
    ids: list[int] = []

    def make(email: str | None = None) -> dict[str, Any]:
        sub = f"repo-test-{uuid.uuid4().hex}"
        user = repo.upsert_user(conn, sub, email or f"{sub}@example.test")
        ids.append(user["id"])
        user["google_sub"] = sub
        return user

    yield make
    conn.commit()  # an aborted transaction is rolled back by this, which is what is wanted
    for user_id in ids:
        repo.delete_user(conn, user_id)
    conn.commit()


def new_commute(**over: Any) -> dict[str, Any]:
    """A commute as `create_commute` takes it, with one ride."""
    commute: dict[str, Any] = {
        "name": "Home to work",
        "days": [1, 2, 3, 4, 5],
        "leave_time": "08:05",
        "arrive_by": "09:10",
        "start_walk_s": 300,
        "end_walk_s": 240,
        "margin_s": 420,
        "gap_s": 900,
        "active": True,
        "legs": [ride_leg("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123, "S")],
    }
    return commute | over


def two_rides() -> list[dict[str, Any]]:
    """4 to Union Sq, 120 s walk, 6 onwards: a ride, a walk and a ride."""
    return [
        ride_leg("4", GRAND_CENTRAL_456, UNION_SQ_456, "S"),
        walk_leg(120),
        ride_leg("6", UNION_SQ_456, "640", "S"),
    ]


def assert_same(got: dict[str, Any], expected: dict[str, Any]) -> None:
    for key in SCALARS:
        assert got[key] == expected[key], key
    assert cores(got["legs"]) == cores(expected["legs"])


def count(conn, table: str, where: str, *params: Any) -> int:
    row = conn.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}", params).fetchone()
    return row["n"]


def add_log(conn, commute_id: int, kind: str, body: str, error: str | None, at: dt.datetime):
    conn.execute(
        "INSERT INTO notification_log (commute_id, service_date, kind, body, error, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (commute_id, dt.date(2030, 1, 7), kind, body, error, at),
    )


def add_state(conn, commute_id: int, day: dt.date = dt.date(2030, 1, 7)) -> None:
    conn.execute(
        "INSERT INTO notify_state (commute_id, service_date, status, sent_problem, sent_count, "
        "last_sent_slack_s) VALUES (%s, %s, 'late', true, 1, -120)",
        (commute_id, day),
    )


# --- notify state ---------------------------------------------------------------------------


def test_notify_state_keeps_the_ok_looks_in_a_row(repo, conn, make_user):
    from app.notify import NotifyState

    user = make_user()
    cid = repo.create_commute(conn, user["id"], new_commute(legs=two_rides()))
    day = dt.date(2030, 1, 7)
    assert repo.get_notify_state(conn, cid, day) is None

    first = NotifyState("ok", True, 2, -120, 1)
    repo.save_notify_state(conn, cid, day, first)
    assert repo.get_notify_state(conn, cid, day) == first

    # A second save for the same commute and date replaces the row, ok_looks included.
    second = NotifyState("ok", False, 2, -120, 0)
    repo.save_notify_state(conn, cid, day, second)
    assert repo.get_notify_state(conn, cid, day) == second


def test_a_state_row_written_before_ok_looks_existed_reads_as_zero(repo, conn, make_user):
    user = make_user()
    cid = repo.create_commute(conn, user["id"], new_commute(legs=two_rides()))
    add_state(conn, cid)  # the column list of before: no ok_looks
    assert repo.get_notify_state(conn, cid, dt.date(2030, 1, 7)).ok_looks == 0


# --- users -----------------------------------------------------------------------------------


def test_upsert_user_creates_a_user_with_no_phone(repo, conn, make_user):
    user = make_user("new@example.test")
    assert isinstance(user["id"], int)
    assert user["email"] == "new@example.test"
    assert user["phone"] is None
    assert user["phone_verified"] is False
    assert user["sms_opt_in"] is False


def test_upsert_user_is_idempotent_per_google_sub(repo, conn, make_user):
    first = make_user("same@example.test")
    again = repo.upsert_user(conn, first["google_sub"], "same@example.test")
    assert again["id"] == first["id"]
    assert count(conn, "app_user", "google_sub = %s", first["google_sub"]) == 1


def test_upsert_user_updates_the_email_and_keeps_the_id(repo, conn, make_user):
    first = make_user("old@example.test")
    again = repo.upsert_user(conn, first["google_sub"], "renamed@example.test")
    assert again["id"] == first["id"]
    assert again["email"] == "renamed@example.test"
    assert count(conn, "app_user", "google_sub = %s", first["google_sub"]) == 1
    # And the change is stored, not only returned.
    row = conn.execute("SELECT email FROM app_user WHERE id = %s", (first["id"],)).fetchone()
    assert row["email"] == "renamed@example.test"


def test_different_google_subs_are_different_users(make_user):
    a, b = make_user(), make_user()
    assert a["id"] != b["id"]


def test_upsert_user_keeps_the_verified_phone(repo, conn, make_user):
    user = make_user()
    repo.set_verified_phone(conn, user["id"], "+12125550123")
    again = repo.upsert_user(conn, user["google_sub"], "other@example.test")
    assert again["phone"] == "+12125550123"
    assert again["phone_verified"] is True
    assert again["sms_opt_in"] is True


def test_set_verified_phone_verifies_and_opts_in(repo, conn, make_user):
    user = make_user()
    repo.set_verified_phone(conn, user["id"], "+12125550123")
    after = repo.upsert_user(conn, user["google_sub"], user["email"])
    assert after["phone"] == "+12125550123"
    assert after["phone_verified"] is True
    assert after["sms_opt_in"] is True
    row = conn.execute(
        "SELECT phone_verified_at FROM app_user WHERE id = %s", (user["id"],)
    ).fetchone()
    assert row["phone_verified_at"] is not None


def test_set_verified_phone_replaces_an_earlier_phone(repo, conn, make_user):
    user = make_user()
    repo.set_verified_phone(conn, user["id"], "+12125550123")
    repo.set_verified_phone(conn, user["id"], "+442071838750")
    after = repo.upsert_user(conn, user["google_sub"], user["email"])
    assert after["phone"] == "+442071838750"
    assert after["phone_verified"] is True


def test_set_verified_phone_touches_only_that_user(repo, conn, make_user):
    a, b = make_user(), make_user()
    repo.set_verified_phone(conn, a["id"], "+12125550123")
    other = repo.upsert_user(conn, b["google_sub"], b["email"])
    assert other["phone"] is None
    assert other["phone_verified"] is False
    assert other["sms_opt_in"] is False


# --- create, get, list ------------------------------------------------------------------------


def test_create_returns_an_id_and_get_returns_what_was_stored(repo, conn, make_user):
    user = make_user()
    commute = new_commute()
    commute_id = repo.create_commute(conn, user["id"], commute)
    assert isinstance(commute_id, int)
    got = repo.get_commute(conn, user["id"], commute_id)
    assert got["id"] == commute_id
    assert_same(got, commute)


def test_times_come_back_as_hh_mm_strings(repo, conn, make_user):
    user = make_user()
    commute_id = repo.create_commute(
        conn, user["id"], new_commute(leave_time="00:00", arrive_by="23:59")
    )
    got = repo.get_commute(conn, user["id"], commute_id)
    assert got["leave_time"] == "00:00"
    assert got["arrive_by"] == "23:59"


@pytest.mark.parametrize("days", [[1], [7], [1, 3, 5], [1, 2, 3, 4, 5, 6, 7], [6, 7]])
def test_days_round_trip_as_a_list_of_ints(repo, conn, make_user, days):
    user = make_user()
    commute_id = repo.create_commute(conn, user["id"], new_commute(days=days))
    assert repo.get_commute(conn, user["id"], commute_id)["days"] == days


def test_the_numbers_and_flags_round_trip(repo, conn, make_user):
    user = make_user()
    commute = new_commute(
        name="Night shift", start_walk_s=0, end_walk_s=0, margin_s=0, gap_s=45, active=False
    )
    commute_id = repo.create_commute(conn, user["id"], commute)
    got = repo.get_commute(conn, user["id"], commute_id)
    assert (got["start_walk_s"], got["end_walk_s"]) == (0, 0)
    assert (got["margin_s"], got["gap_s"]) == (0, 45)
    assert got["active"] is False
    assert got["name"] == "Night shift"


def test_legs_come_back_in_the_order_given(repo, conn, make_user):
    user = make_user()
    legs = [
        ride_leg("7", "723", TIMES_SQ_7, "S"),
        walk_leg(180),
        ride_leg("1", TIMES_SQ_123, FOURTEENTH_ST_123, "S"),
        walk_leg(300),
        ride_leg("F", "D19", "D20", "S"),
    ]
    commute_id = repo.create_commute(conn, user["id"], new_commute(legs=legs))
    got = repo.get_commute(conn, user["id"], commute_id)
    assert cores(got["legs"]) == cores(legs)
    assert [leg["kind"] for leg in got["legs"]] == ["ride", "walk", "ride", "walk", "ride"]


def test_a_walk_of_zero_seconds_is_kept(repo, conn, make_user):
    user = make_user()
    legs = [
        ride_leg("6", "629", UNION_SQ_456, "S"),
        walk_leg(0),
        ride_leg("L", UNION_SQ_L, BEDFORD_L, "S"),
    ]
    commute_id = repo.create_commute(conn, user["id"], new_commute(legs=legs))
    got = repo.get_commute(conn, user["id"], commute_id)
    assert cores(got["legs"]) == cores(legs)


def test_get_commute_is_none_for_a_missing_id(repo, conn, make_user):
    user = make_user()
    assert repo.get_commute(conn, user["id"], 2_000_000_000) is None


def test_get_commute_is_none_for_another_users_commute(repo, conn, make_user):
    owner, other = make_user(), make_user()
    commute_id = repo.create_commute(conn, owner["id"], new_commute())
    assert repo.get_commute(conn, other["id"], commute_id) is None
    assert repo.get_commute(conn, owner["id"], commute_id) is not None


def test_list_commutes_is_empty_for_a_new_user(repo, conn, make_user):
    assert repo.list_commutes(conn, make_user()["id"]) == []


def test_list_commutes_returns_the_users_commutes_with_their_legs(repo, conn, make_user):
    user = make_user()
    first = repo.create_commute(conn, user["id"], new_commute(name="First"))
    second = repo.create_commute(
        conn, user["id"], new_commute(name="Second", legs=two_rides(), days=[6])
    )
    listed = {c["id"]: c for c in repo.list_commutes(conn, user["id"])}
    assert set(listed) == {first, second}
    assert_same(listed[first], new_commute(name="First"))
    assert_same(listed[second], new_commute(name="Second", legs=two_rides(), days=[6]))


def test_list_commutes_never_includes_another_users(repo, conn, make_user):
    a, b = make_user(), make_user()
    mine = repo.create_commute(conn, a["id"], new_commute(name="Mine"))
    theirs = repo.create_commute(conn, b["id"], new_commute(name="Theirs"))
    assert [c["id"] for c in repo.list_commutes(conn, a["id"])] == [mine]
    assert [c["id"] for c in repo.list_commutes(conn, b["id"])] == [theirs]


def test_two_commutes_of_one_user_keep_their_own_legs(repo, conn, make_user):
    user = make_user()
    a = repo.create_commute(conn, user["id"], new_commute(legs=two_rides()))
    b = repo.create_commute(conn, user["id"], new_commute())
    assert len(repo.get_commute(conn, user["id"], a)["legs"]) == 3
    assert len(repo.get_commute(conn, user["id"], b)["legs"]) == 1


def test_creating_a_commute_for_an_unknown_user_fails(repo, conn):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        repo.create_commute(conn, 2_000_000_000, new_commute())
    conn.rollback()


# --- update -----------------------------------------------------------------------------------


def test_update_replaces_the_fields_and_the_legs(repo, conn, make_user):
    user = make_user()
    commute_id = repo.create_commute(conn, user["id"], new_commute(legs=two_rides()))
    changed = new_commute(
        name="Evening",
        days=[1, 3],
        leave_time="17:30",
        arrive_by="18:45",
        start_walk_s=60,
        end_walk_s=0,
        margin_s=300,
        gap_s=480,
        active=False,
        legs=[ride_leg("1", FOURTEENTH_ST_123, COLUMBUS_CIRCLE, "N")],
    )
    assert repo.update_commute(conn, user["id"], commute_id, changed) is True
    got = repo.get_commute(conn, user["id"], commute_id)
    assert got["id"] == commute_id
    assert_same(got, changed)
    assert count(conn, "commute_leg", "commute_id = %s", commute_id) == 1


def test_update_can_grow_the_legs(repo, conn, make_user):
    user = make_user()
    commute_id = repo.create_commute(conn, user["id"], new_commute())
    assert repo.update_commute(conn, user["id"], commute_id, new_commute(legs=two_rides()))
    got = repo.get_commute(conn, user["id"], commute_id)
    assert cores(got["legs"]) == cores(two_rides())
    assert count(conn, "commute_leg", "commute_id = %s", commute_id) == 3


def test_update_with_the_same_commute_changes_nothing(repo, conn, make_user):
    user = make_user()
    commute = new_commute(legs=two_rides())
    commute_id = repo.create_commute(conn, user["id"], commute)
    assert repo.update_commute(conn, user["id"], commute_id, commute) is True
    assert_same(repo.get_commute(conn, user["id"], commute_id), commute)
    assert count(conn, "commute_leg", "commute_id = %s", commute_id) == 3


def test_update_leaves_the_other_commutes_alone(repo, conn, make_user):
    user = make_user()
    a = repo.create_commute(conn, user["id"], new_commute(name="A", legs=two_rides()))
    b = repo.create_commute(conn, user["id"], new_commute(name="B"))
    repo.update_commute(conn, user["id"], a, new_commute(name="A2"))
    assert_same(repo.get_commute(conn, user["id"], b), new_commute(name="B"))


def test_update_of_another_users_commute_is_false_and_changes_nothing(repo, conn, make_user):
    owner, other = make_user(), make_user()
    original = new_commute(legs=two_rides())
    commute_id = repo.create_commute(conn, owner["id"], original)
    result = repo.update_commute(
        conn, other["id"], commute_id, new_commute(name="Stolen", legs=[walk_leg(5)])
    )
    assert result is False
    assert_same(repo.get_commute(conn, owner["id"], commute_id), original)
    assert count(conn, "commute_leg", "commute_id = %s", commute_id) == 3


def test_update_of_a_missing_commute_is_false(repo, conn, make_user):
    user = make_user()
    assert repo.update_commute(conn, user["id"], 2_000_000_000, new_commute()) is False


# --- delete -----------------------------------------------------------------------------------


def test_delete_removes_the_commute(repo, conn, make_user):
    user = make_user()
    commute_id = repo.create_commute(conn, user["id"], new_commute())
    assert repo.delete_commute(conn, user["id"], commute_id) is True
    assert repo.get_commute(conn, user["id"], commute_id) is None
    assert repo.list_commutes(conn, user["id"]) == []
    assert repo.delete_commute(conn, user["id"], commute_id) is False


def test_delete_of_another_users_commute_is_false_and_removes_nothing(repo, conn, make_user):
    owner, other = make_user(), make_user()
    commute_id = repo.create_commute(conn, owner["id"], new_commute(legs=two_rides()))
    assert repo.delete_commute(conn, other["id"], commute_id) is False
    assert repo.get_commute(conn, owner["id"], commute_id) is not None
    assert count(conn, "commute_leg", "commute_id = %s", commute_id) == 3


def test_delete_of_a_missing_commute_is_false(repo, conn, make_user):
    assert repo.delete_commute(conn, make_user()["id"], 2_000_000_000) is False


def test_delete_cascades_legs_notify_state_and_log(repo, conn, make_user):
    user = make_user()
    doomed = repo.create_commute(conn, user["id"], new_commute(legs=two_rides()))
    kept = repo.create_commute(conn, user["id"], new_commute(name="Kept", legs=two_rides()))
    at = dt.datetime(2030, 1, 7, 12, 0, tzinfo=dt.UTC)
    for commute_id in (doomed, kept):
        add_state(conn, commute_id)
        add_log(conn, commute_id, "problem", "Late", None, at)
    assert count(conn, "commute_leg", "commute_id = %s", doomed) == 3

    assert repo.delete_commute(conn, user["id"], doomed) is True

    assert count(conn, "commute_leg", "commute_id = %s", doomed) == 0
    assert count(conn, "notify_state", "commute_id = %s", doomed) == 0
    assert count(conn, "notification_log", "commute_id = %s", doomed) == 0
    assert repo.notifications_for(conn, doomed) == []
    # The other commute keeps everything.
    assert count(conn, "commute_leg", "commute_id = %s", kept) == 3
    assert count(conn, "notify_state", "commute_id = %s", kept) == 1
    assert len(repo.notifications_for(conn, kept)) == 1


def test_deleting_a_user_cascades_everything(repo, conn, make_user):
    victim, bystander = make_user(), make_user()
    ids = {}
    for who in (victim, bystander):
        commute_id = repo.create_commute(conn, who["id"], new_commute(legs=two_rides()))
        ids[who["id"]] = commute_id
        add_state(conn, commute_id)
        add_log(conn, commute_id, "problem", "Late", None, dt.datetime.now(dt.UTC))
        conn.execute(
            "INSERT INTO phone_verification (user_id, phone, code_hash, expires_at, attempts, "
            "sends, window_started_at) VALUES (%s, '+12125550123', 'hash', now(), 0, 1, now())",
            (who["id"],),
        )
    gone = ids[victim["id"]]
    kept = ids[bystander["id"]]

    repo.delete_user(conn, victim["id"])

    assert count(conn, "app_user", "id = %s", victim["id"]) == 0
    assert count(conn, "commute", "id = %s", gone) == 0
    assert count(conn, "commute_leg", "commute_id = %s", gone) == 0
    assert count(conn, "notify_state", "commute_id = %s", gone) == 0
    assert count(conn, "notification_log", "commute_id = %s", gone) == 0
    assert count(conn, "phone_verification", "user_id = %s", victim["id"]) == 0
    assert repo.get_commute(conn, victim["id"], gone) is None
    # Another user keeps all of theirs.
    assert count(conn, "app_user", "id = %s", bystander["id"]) == 1
    assert repo.get_commute(conn, bystander["id"], kept) is not None
    assert count(conn, "commute_leg", "commute_id = %s", kept) == 3
    assert count(conn, "notify_state", "commute_id = %s", kept) == 1
    assert count(conn, "notification_log", "commute_id = %s", kept) == 1
    assert count(conn, "phone_verification", "user_id = %s", bystander["id"]) == 1


def test_a_deleted_user_who_signs_in_again_starts_empty(repo, conn, make_user):
    user = make_user("again@example.test")
    repo.create_commute(conn, user["id"], new_commute())
    repo.set_verified_phone(conn, user["id"], "+12125550123")
    repo.delete_user(conn, user["id"])
    again = repo.upsert_user(conn, user["google_sub"], "again@example.test")
    try:
        assert again["phone"] is None
        assert again["sms_opt_in"] is False
        assert repo.list_commutes(conn, again["id"]) == []
    finally:
        conn.commit()
        repo.delete_user(conn, again["id"])


def test_deleting_a_missing_user_does_nothing(repo, conn):
    repo.delete_user(conn, 2_000_000_000)


# --- notifications ----------------------------------------------------------------------------


def test_notifications_for_is_empty_without_any(repo, conn, make_user):
    user = make_user()
    commute_id = repo.create_commute(conn, user["id"], new_commute())
    assert repo.notifications_for(conn, commute_id) == []


def test_notifications_for_lists_oldest_first(repo, conn, make_user):
    user = make_user()
    commute_id = repo.create_commute(conn, user["id"], new_commute())
    base = dt.datetime(2030, 1, 7, 12, 0, tzinfo=dt.UTC)
    # Inserted newest first, so the order is by time and not by when the row was written.
    add_log(conn, commute_id, "recovered", "Back to normal", None, base + dt.timedelta(minutes=20))
    add_log(conn, commute_id, "problem", "Late today", None, base)
    add_log(conn, commute_id, "worse", "Later still", "twilio down", base + dt.timedelta(minutes=5))
    rows = repo.notifications_for(conn, commute_id)
    assert [r["kind"] for r in rows] == ["problem", "worse", "recovered"]
    assert [r["body"] for r in rows] == ["Late today", "Later still", "Back to normal"]
    assert [r["error"] for r in rows] == [None, "twilio down", None]


def test_notifications_for_orders_rows_made_at_the_same_instant_by_insertion(repo, conn, make_user):
    user = make_user()
    commute_id = repo.create_commute(conn, user["id"], new_commute())
    at = dt.datetime(2030, 1, 7, 12, 0, tzinfo=dt.UTC)
    for n in range(5):
        add_log(conn, commute_id, "problem", f"message {n}", None, at)
    rows = repo.notifications_for(conn, commute_id)
    assert [r["body"] for r in rows] == [f"message {n}" for n in range(5)]


def test_notifications_for_returns_only_that_commutes_rows(repo, conn, make_user):
    user = make_user()
    a = repo.create_commute(conn, user["id"], new_commute(name="A"))
    b = repo.create_commute(conn, user["id"], new_commute(name="B"))
    at = dt.datetime(2030, 1, 7, 12, 0, tzinfo=dt.UTC)
    add_log(conn, a, "problem", "for A", None, at)
    add_log(conn, b, "problem", "for B", None, at)
    assert [r["body"] for r in repo.notifications_for(conn, a)] == ["for A"]
    assert [r["body"] for r in repo.notifications_for(conn, b)] == ["for B"]
