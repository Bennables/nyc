"""Shared pieces of the commute tests: real station ids, request builders and an authenticated app.

The station and route ids below are real ones from the MTA subway feed in gtfs/gtfs_subway. The
facts each one stands for were read from that feed (stop_times, transfers.txt) and from the dataset
the loader builds, and are noted next to the id, so a change in the data shows up as a clear test
failure and not as a mystery.

Nothing here imports the commute code at module level: the tests import it lazily, so that pytest
can always collect them.
"""

from __future__ import annotations

import uuid
from typing import Any

import redis
from fastapi.testclient import TestClient

from app.settings import Settings

JSON = {"content-type": "application/json"}

# --- Stations and routes ---------------------------------------------------------------------

# Line 1 (Broadway - 7 Av local), the whole line runs north-south.
# In the feed a "N" trip is uptown (towards Van Cortlandt Park) and a "S" trip is downtown.
COLUMBUS_CIRCLE = "125"  # 59 St-Columbus Circle (1, 2)
FOURTEENTH_ST_123 = "132"  # 14 St (1, 2, 3)
TIMES_SQ_123 = "127"  # Times Sq-42 St (1, 2, 3)
VAN_CORTLANDT = "101"  # Van Cortlandt Park-242 St, the north terminal of the 1.
#   From 101 no subway_transfer row leaves and no proximity_link row reaches another subway
#   station, so no walk is known from it to any other station: it is the "no known walk" case.

# The 4, 5 and 6 share the Lexington Av line; 4 and 6 both call at all of these.
GRAND_CENTRAL_456 = "631"  # Grand Central-42 St (4, 5, 6)
UNION_SQ_456 = "635"  # 14 St-Union Sq (4, 5, 6)
BROOKLYN_BRIDGE = "640"  # Brooklyn Bridge-City Hall (6)
FIFTY_NINTH_456 = "629"  # 59 St (4, 5, 6)

# The L has its own station at Union Sq. subway_transfer links 635 and L03 (180 s, both ways).
UNION_SQ_L = "L03"  # 14 St-Union Sq (L only)
BEDFORD_L = "L08"  # Bedford Av (L), after Union Sq going S (towards Canarsie)

# The 7, the 42 St shuttle (GS) and the 1 meet at Times Sq, in three different stations.
# subway_transfer: 725 -> 902 is 300 s, 725 -> 127 is 180 s, 132 -> D19 is 300 s.
GRAND_CENTRAL_7 = "723"  # Grand Central-42 St (7)
TIMES_SQ_7 = "725"  # Times Sq-42 St (7)
TIMES_SQ_GS = "902"  # Times Sq-42 St (GS)
GRAND_CENTRAL_GS = "901"  # Grand Central-42 St (GS)
FOURTEENTH_ST_F = "D19"  # 14 St (F, M)
W4_ST_F = "D20"  # W 4 St-Wash Sq (F), after D19 going S

# Line A has two southern branches. No trip goes from one branch's terminal to the other's, so
# neither direction fits: "impossible direction".
LEFFERTS = "A65"  # Ozone Park-Lefferts Blvd (A)
ROCKAWAY_PARK = "H15"  # Rockaway Park-Beach 116 St (A, H)

# Two stations of the A in the same order as the trains run (S: 59 St-Columbus Circle to 14 St).
A_COLUMBUS_CIRCLE = "A24"  # 59 St-Columbus Circle (A, B, C, D)
A_FOURTEENTH = "A31"  # 14 St (A, C, E)

# Change of train inside one station (transfers.txt rows from a station to itself, spec 15.8).
# 125 (59 St-Columbus Circle): 180 s.  128 (34 St-Penn Station): 300 s.  635 (Union Sq): 0 s, so the
# floor applies.  226 (116 St, 2 and 3): no row at all, so the fallback applies.
LINCOLN_CENTER = "124"  # 66 St-Lincoln Center (1, 2), after 125 going N
PENN_STATION_123 = "128"  # 34 St-Penn Station (1, 2, 3)
HARLEM_116 = "226"  # 116 St (2, 3)
HARLEM_135 = "224"  # 135 St (2, 3), north of 116 St
CENTRAL_PARK_NORTH = "227"  # 110 St-Central Park North (2, 3), south of 116 St
SAME_STATION_FALLBACK_WALK_S = 120  # spec 15.8, SAME_STATION_TRANSFER_S
MIN_TRANSFER_S = 60  # spec 15.8, MIN_TRANSFER_S


# --- Request and response builders -----------------------------------------------------------


def pick(
    route_id: str, from_station_id: str, to_station_id: str, transfer_walk_s: int | None = None
) -> dict[str, Any]:
    """One ride as the user picks it: no direction, and optionally the walk before it."""
    out: dict[str, Any] = {
        "route_id": route_id,
        "from_station_id": from_station_id,
        "to_station_id": to_station_id,
    }
    if transfer_walk_s is not None:
        out["transfer_walk_s"] = transfer_walk_s
    return out


def commute_body(rides: list[dict[str, Any]] | None = None, **over: Any) -> dict[str, Any]:
    """A full POST/PUT body. Every optional field is given, so no default is relied upon."""
    body: dict[str, Any] = {
        "name": "Morning",
        "days": [1, 2, 3, 4, 5],
        "leave_time": "08:00",
        "arrive_by": "09:00",
        "start_walk_s": 300,
        "end_walk_s": 240,
        "margin_s": 420,
        "gap_s": 900,
        "active": True,
        "rides": rides if rides is not None else [pick("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123)],
    }
    return body | over


def minimal_body(rides: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Only what the user must give: the schedule and the rides."""
    return {
        "name": "Minimal",
        "days": [2],
        "leave_time": "07:30",
        "arrive_by": "08:30",
        "rides": rides if rides is not None else [pick("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123)],
    }


def ride_leg(route_id: str, from_id: str, to_id: str, direction: str) -> dict[str, Any]:
    return {
        "kind": "ride",
        "route_id": route_id,
        "from_station_id": from_id,
        "to_station_id": to_id,
        "direction": direction,
    }


def walk_leg(walk_s: int) -> dict[str, Any]:
    return {"kind": "walk", "walk_s": walk_s}


def core(leg: dict[str, Any]) -> dict[str, Any]:
    """The fields of a leg that matter: a ride's route, stations and direction, a walk's seconds.

    The rest (a ride's `walk_s`, a walk's null route) is left to the implementation.
    """
    if leg["kind"] == "walk":
        return {"kind": "walk", "walk_s": leg["walk_s"]}
    return {
        k: leg[k] for k in ("kind", "route_id", "from_station_id", "to_station_id", "direction")
    }


def cores(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [core(leg) for leg in legs]


# --- A fake notifier and an authenticated app ------------------------------------------------


class FakeNotifier:
    """Records every message instead of sending it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def send(self, to: str, body: str) -> None:
        self.calls.append((to, body))


def app_settings(settings: Settings) -> Settings:
    """The settings an authenticated app needs, with a Redis key prefix of its own."""
    return settings.model_copy(
        update={
            "session_secret": "test-secret",
            "google_client_id": "id",
            "google_client_secret": "secret",
            "cache_prefix": f"nyc_test_commute_{uuid.uuid4().hex[:8]}",
        }
    )


def delete_prefix(settings: Settings) -> None:
    """Remove every Redis key under the settings' prefix."""
    if not settings.redis_url:
        return
    try:
        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1)
        keys = list(client.scan_iter(match=f"{settings.cache_prefix}:*"))
        if keys:
            client.delete(*keys)
    except redis.RedisError:
        pass


class Users:
    """Signs fake Google users in, each with a client (and cookie jar) of their own.

    Sign-in goes through the real callback route, with `auth.exchange_code` replaced to return
    the identity wanted. Every user made is deleted again (DELETE /api/me) when the test ends.
    """

    def __init__(self, monkeypatch) -> None:
        self._monkeypatch = monkeypatch
        self.clients: list[TestClient] = []

    def sign_in(self, app_client: TestClient, email: str | None = None) -> TestClient:
        from app import auth

        sub = f"sub-{uuid.uuid4().hex}"
        identity = auth.Identity(sub=sub, email=email or f"{sub}@example.test")
        self._monkeypatch.setattr(auth, "exchange_code", lambda request: identity)
        # A client that shares the app (and its state) but not the cookies of `app_client`.
        client = TestClient(app_client.app)
        response = client.get(
            "/api/auth/google/callback", params={"code": "c", "state": "s"}, follow_redirects=False
        )
        assert response.status_code in (302, 303, 307), response.text
        client.google_sub = sub  # type: ignore[attr-defined]
        self.clients.append(client)
        return client

    def close(self) -> None:
        for client in self.clients:
            client.delete("/api/me", headers=JSON)
