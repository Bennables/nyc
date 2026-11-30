"""Users, their commutes, and what the watcher has told them (design document 15.7).

Every function takes a connection and leaves the transaction to the caller. A commute is a dict:
its name, days (ISO weekdays), `leave_time` and `arrive_by` as "HH:MM", the walks, the margin and
the gap, whether it is active, and `legs`: a ride is {kind, route_id, from_station_id,
to_station_id, direction} and a walk is {kind, walk_s}. Reading one back adds its `id`.
"""

from __future__ import annotations

import datetime as dt
import hmac
from typing import Any

import psycopg

from .notify import NotifyState

_USER = "id, email, phone, phone_verified_at IS NOT NULL AS phone_verified, sms_opt_in, google_sub"

_COMMUTE = (
    "c.id, c.user_id, c.name, c.days, to_char(c.leave_time, 'HH24:MI') AS leave_time, "
    "to_char(c.arrive_by, 'HH24:MI') AS arrive_by, c.start_walk_s, c.end_walk_s, c.margin_s, "
    "c.gap_s, c.active"
)


# ---- users ---------------------------------------------------------------------------------


def upsert_user(conn: psycopg.Connection, google_sub: str, email: str) -> dict[str, Any]:
    """The user of a Google identity, made on the first visit and with the latest email."""
    return conn.execute(
        "INSERT INTO app_user (google_sub, email) VALUES (%s, %s) "
        "ON CONFLICT (google_sub) DO UPDATE SET email = EXCLUDED.email "
        f"RETURNING {_USER}",
        (google_sub, email),
    ).fetchone()


def get_user(conn: psycopg.Connection, user_id: int) -> dict[str, Any] | None:
    return conn.execute(f"SELECT {_USER} FROM app_user WHERE id = %s", (user_id,)).fetchone()


def set_verified_phone(conn: psycopg.Connection, user_id: int, phone: str) -> None:
    """Record `phone` as the user's, proved by a code, and as agreed to receive messages."""
    conn.execute(
        "UPDATE app_user SET phone = %s, phone_verified_at = now(), sms_opt_in = true "
        "WHERE id = %s",
        (phone, user_id),
    )


def clear_phone(conn: psycopg.Connection, user_id: int) -> None:
    """Forget the user's phone and stop messaging them."""
    conn.execute(
        "UPDATE app_user SET phone = NULL, phone_verified_at = NULL, sms_opt_in = false "
        "WHERE id = %s",
        (user_id,),
    )
    conn.execute("DELETE FROM phone_verification WHERE user_id = %s", (user_id,))


def issue_phone_code(
    conn: psycopg.Connection,
    user_id: int,
    phone: str,
    code_hash: str,
    *,
    max_sends: int = 3,
    window_s: int = 3600,
    ttl_s: int = 600,
) -> bool:
    """Keep `code_hash` as the code to prove `phone`, replacing any earlier one. False, and
    nothing changed, when the user has already asked for `max_sends` codes within `window_s`."""
    row = conn.execute(
        "SELECT sends, window_started_at > now() - make_interval(secs => %s) AS in_window "
        "FROM phone_verification WHERE user_id = %s FOR UPDATE",
        (window_s, user_id),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO phone_verification (user_id, phone, code_hash, expires_at, sends) "
            "VALUES (%s, %s, %s, now() + make_interval(secs => %s), 1)",
            (user_id, phone, code_hash, ttl_s),
        )
        return True
    if row["in_window"] and row["sends"] >= max_sends:
        return False
    conn.execute(
        "UPDATE phone_verification SET phone = %s, code_hash = %s, attempts = 0, "
        "expires_at = now() + make_interval(secs => %s), "
        "sends = CASE WHEN %s THEN sends + 1 ELSE 1 END, "
        "window_started_at = CASE WHEN %s THEN window_started_at ELSE now() END "
        "WHERE user_id = %s",
        (phone, code_hash, ttl_s, row["in_window"], row["in_window"], user_id),
    )
    return True


def verify_phone_code(
    conn: psycopg.Connection, user_id: int, code_hash: str, *, max_attempts: int = 5
) -> str | None:
    """Check a code. When it is right, the user's phone becomes the one it was sent to, verified
    and opted in, the code is used up, and that phone is returned. Otherwise None, and a wrong
    guess is counted: after `max_attempts` of them even the right code no longer works."""
    row = conn.execute(
        "SELECT phone, code_hash, attempts, expires_at > now() AS live "
        "FROM phone_verification WHERE user_id = %s FOR UPDATE",
        (user_id,),
    ).fetchone()
    if row is None or not row["live"] or row["attempts"] >= max_attempts:
        return None
    if not hmac.compare_digest(row["code_hash"], code_hash):
        conn.execute(
            "UPDATE phone_verification SET attempts = attempts + 1 WHERE user_id = %s", (user_id,)
        )
        return None
    set_verified_phone(conn, user_id, row["phone"])
    conn.execute("DELETE FROM phone_verification WHERE user_id = %s", (user_id,))
    return row["phone"]


def delete_user(conn: psycopg.Connection, user_id: int) -> None:
    """Delete a user and, by cascade, their commutes, state, log and pending code."""
    conn.execute("DELETE FROM app_user WHERE id = %s", (user_id,))


# ---- commutes ------------------------------------------------------------------------------


def _insert_legs(conn: psycopg.Connection, commute_id: int, legs: list[dict[str, Any]]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO commute_leg (commute_id, position, kind, route_id, from_station_id, "
            "to_station_id, direction, walk_s) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    commute_id,
                    position,
                    leg["kind"],
                    leg.get("route_id"),
                    leg.get("from_station_id"),
                    leg.get("to_station_id"),
                    leg.get("direction"),
                    leg.get("walk_s") or 0,
                )
                for position, leg in enumerate(legs)
            ],
        )


def _fields(commute: dict[str, Any]) -> tuple[Any, ...]:
    return (
        commute["name"],
        list(commute["days"]),
        commute["leave_time"],
        commute["arrive_by"],
        commute.get("start_walk_s", 0),
        commute.get("end_walk_s", 0),
        commute.get("margin_s", 600),
        commute.get("gap_s", 600),
        commute.get("active", True),
    )


def create_commute(conn: psycopg.Connection, user_id: int, commute: dict[str, Any]) -> int:
    row = conn.execute(
        "INSERT INTO commute (user_id, name, days, leave_time, arrive_by, start_walk_s, "
        "end_walk_s, margin_s, gap_s, active) "
        "VALUES (%s, %s, %s, %s::time, %s::time, %s, %s, %s, %s, %s) RETURNING id",
        (user_id, *_fields(commute)),
    ).fetchone()
    _insert_legs(conn, row["id"], commute["legs"])
    return row["id"]


def _legs_of(conn: psycopg.Connection, commute_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    legs: dict[int, list[dict[str, Any]]] = {i: [] for i in commute_ids}
    for r in conn.execute(
        "SELECT commute_id, kind, route_id, from_station_id, to_station_id, direction, walk_s "
        "FROM commute_leg WHERE commute_id = ANY(%s) ORDER BY commute_id, position",
        (commute_ids,),
    ):
        if r["kind"] == "walk":
            leg = {"kind": "walk", "walk_s": r["walk_s"]}
        else:
            leg = {
                "kind": "ride",
                "route_id": r["route_id"],
                "from_station_id": r["from_station_id"],
                "to_station_id": r["to_station_id"],
                "direction": r["direction"],
            }
        legs[r["commute_id"]].append(leg)
    return legs


def _with_legs(conn: psycopg.Connection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    legs = _legs_of(conn, [r["id"] for r in rows])
    return [{**r, "days": list(r["days"]), "legs": legs[r["id"]]} for r in rows]


def get_commute(conn: psycopg.Connection, user_id: int, commute_id: int) -> dict[str, Any] | None:
    rows = conn.execute(
        f"SELECT {_COMMUTE} FROM commute c WHERE c.id = %s AND c.user_id = %s",
        (commute_id, user_id),
    ).fetchall()
    return _with_legs(conn, rows)[0] if rows else None


def list_commutes(conn: psycopg.Connection, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"SELECT {_COMMUTE} FROM commute c WHERE c.user_id = %s ORDER BY c.id", (user_id,)
    ).fetchall()
    return _with_legs(conn, rows)


def update_commute(
    conn: psycopg.Connection, user_id: int, commute_id: int, commute: dict[str, Any]
) -> bool:
    """Replace a commute's fields and legs. False when the user has no such commute."""
    row = conn.execute(
        "UPDATE commute SET name = %s, days = %s, leave_time = %s::time, arrive_by = %s::time, "
        "start_walk_s = %s, end_walk_s = %s, margin_s = %s, gap_s = %s, active = %s "
        "WHERE id = %s AND user_id = %s RETURNING id",
        (*_fields(commute), commute_id, user_id),
    ).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM commute_leg WHERE commute_id = %s", (commute_id,))
    _insert_legs(conn, commute_id, commute["legs"])
    return True


def delete_commute(conn: psycopg.Connection, user_id: int, commute_id: int) -> bool:
    deleted = conn.execute(
        "DELETE FROM commute WHERE id = %s AND user_id = %s RETURNING id", (commute_id, user_id)
    ).fetchone()
    return deleted is not None


# ---- what the watcher needs ----------------------------------------------------------------


def active_commutes(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """Every active commute with its legs, and its user's phone: `phone` is None unless the
    phone is verified and the user has agreed to messages."""
    rows = conn.execute(
        f"SELECT {_COMMUTE}, "
        "CASE WHEN u.phone_verified_at IS NOT NULL AND u.sms_opt_in THEN u.phone END AS phone "
        "FROM commute c JOIN app_user u ON u.id = c.user_id WHERE c.active ORDER BY c.id"
    ).fetchall()
    return _with_legs(conn, rows)


def get_notify_state(
    conn: psycopg.Connection, commute_id: int, service_date: dt.date
) -> NotifyState | None:
    r = conn.execute(
        "SELECT status, sent_problem, sent_count, last_sent_slack_s, ok_looks FROM notify_state "
        "WHERE commute_id = %s AND service_date = %s",
        (commute_id, service_date),
    ).fetchone()
    return NotifyState(**r) if r else None


def save_notify_state(
    conn: psycopg.Connection, commute_id: int, service_date: dt.date, state: NotifyState
) -> None:
    conn.execute(
        "INSERT INTO notify_state (commute_id, service_date, status, sent_problem, sent_count, "
        "last_sent_slack_s, ok_looks) VALUES (%s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (commute_id, service_date) DO UPDATE SET status = EXCLUDED.status, "
        "sent_problem = EXCLUDED.sent_problem, sent_count = EXCLUDED.sent_count, "
        "last_sent_slack_s = EXCLUDED.last_sent_slack_s, ok_looks = EXCLUDED.ok_looks",
        (
            commute_id,
            service_date,
            state.status,
            state.sent_problem,
            state.sent_count,
            state.last_sent_slack_s,
            state.ok_looks,
        ),
    )


def log_notification(
    conn: psycopg.Connection,
    commute_id: int,
    service_date: dt.date,
    kind: str,
    body: str,
    error: str | None,
) -> None:
    conn.execute(
        "INSERT INTO notification_log (commute_id, service_date, kind, body, error) "
        "VALUES (%s, %s, %s, %s, %s)",
        (commute_id, service_date, kind, body, error),
    )


def notifications_for(conn: psycopg.Connection, commute_id: int) -> list[dict[str, Any]]:
    """What was sent, or tried, for a commute, oldest first."""
    return conn.execute(
        "SELECT kind, body, error, service_date, created_at FROM notification_log "
        "WHERE commute_id = %s ORDER BY created_at, id",
        (commute_id,),
    ).fetchall()
