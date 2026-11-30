"""The commutes endpoints (spec 15.8), driven through the real app and the real subway dataset.

Users sign in through the real callback route with `auth.exchange_code` replaced (see
commute_helpers.Users). The station ids are real: commute_helpers says why each one was chosen.

The status endpoint reads predictions for the user's *next* leave time, and a test cannot move the
API's clock. So its tests rely on nothing that depends on the date: the response shape, 404 and
401, "unknown" when the stored predictions do not serve the commute, and "late" when the only
train that does serve it runs in the year 2100 (so the arrival is later than any arrive-by).
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from typing import Any

import psycopg
import pytest
import redis
from fastapi.testclient import TestClient

from .commute_helpers import (
    A_COLUMBUS_CIRCLE,
    A_FOURTEENTH,
    BEDFORD_L,
    BROOKLYN_BRIDGE,
    CENTRAL_PARK_NORTH,
    COLUMBUS_CIRCLE,
    FIFTY_NINTH_456,
    FOURTEENTH_ST_123,
    FOURTEENTH_ST_F,
    GRAND_CENTRAL_7,
    GRAND_CENTRAL_456,
    GRAND_CENTRAL_GS,
    HARLEM_116,
    HARLEM_135,
    JSON,
    LEFFERTS,
    LINCOLN_CENTER,
    MIN_TRANSFER_S,
    PENN_STATION_123,
    ROCKAWAY_PARK,
    SAME_STATION_FALLBACK_WALK_S,
    TIMES_SQ_7,
    TIMES_SQ_123,
    TIMES_SQ_GS,
    UNION_SQ_456,
    UNION_SQ_L,
    VAN_CORTLANDT,
    W4_ST_F,
    FakeNotifier,
    Users,
    app_settings,
    commute_body,
    cores,
    delete_prefix,
    minimal_body,
    pick,
    ride_leg,
    walk_leg,
)

COMMUTE_FIELDS = {
    "id",
    "name",
    "days",
    "leave_time",
    "arrive_by",
    "start_walk_s",
    "end_walk_s",
    "margin_s",
    "gap_s",
    "active",
    "legs",
}

# 2100-01-01 UTC. A train that runs then is later than any arrive-by the next week can hold.
FAR = 4_102_444_800


# --- fixtures --------------------------------------------------------------------------------


@pytest.fixture
def start_app(loaded_settings):
    """Starts apps on the loaded dataset, each with a Redis key prefix and a notifier of its own."""
    from app.main import create_app

    stack = ExitStack()
    started: list[TestClient] = []

    def start() -> TestClient:
        settings = app_settings(loaded_settings)
        notifier = FakeNotifier()
        client = stack.enter_context(TestClient(create_app(settings, notifier=notifier)))
        client.settings = settings  # type: ignore[attr-defined]
        client.notifier = notifier  # type: ignore[attr-defined]
        started.append(client)
        return client

    yield start
    stack.close()
    for client in started:
        delete_prefix(client.settings)  # type: ignore[attr-defined]


@pytest.fixture
def app_client(start_app) -> TestClient:
    """An app and a client with no session."""
    return start_app()


@pytest.fixture
def users(monkeypatch, start_app):
    users = Users(monkeypatch)
    yield users
    users.close()


@pytest.fixture
def alice(users, app_client) -> TestClient:
    return users.sign_in(app_client, "alice@example.test")


@pytest.fixture
def bob(users, app_client, alice) -> TestClient:
    """A second user of the same app."""
    return users.sign_in(app_client, "bob@example.test")


@pytest.fixture
def schema_conn(loaded_settings):
    """A connection to the test schema, to add the rows a real dataset never has."""
    with psycopg.connect(
        loaded_settings.database_url,
        autocommit=True,
        options=f"-c search_path={loaded_settings.db_schema}",
    ) as conn:
        yield conn


@pytest.fixture
def proximity_link(schema_conn):
    """Adds subway-to-subway proximity links, and removes them again."""
    added: list[tuple[str, str]] = []

    def add(from_id: str, to_id: str, walk_s: int) -> None:
        schema_conn.execute(
            "INSERT INTO proximity_link (from_mode, from_id, to_mode, to_id, distance_m, "
            "walk_seconds) VALUES ('subway', %s, 'subway', %s, 100, %s)",
            (from_id, to_id, walk_s),
        )
        added.append((from_id, to_id))

    yield add
    for from_id, to_id in added:
        schema_conn.execute(
            "DELETE FROM proximity_link WHERE from_mode = 'subway' AND from_id = %s "
            "AND to_mode = 'subway' AND to_id = %s",
            (from_id, to_id),
        )


@pytest.fixture
def northbound_pattern_for_the_1(schema_conn):
    """Gives the 1 a northbound pattern that calls at 59 St before 14 St.

    The real data only has the 1 going that way southbound, so with this a ride from 59 St to
    14 St fits both directions: an ambiguous direction.
    """
    insert = (
        "INSERT INTO route_pattern (route_id, direction, pattern_no, position, station_id) "
        "VALUES ('1', 'N', 9999, %s, %s)"
    )
    schema_conn.execute(insert, (0, COLUMBUS_CIRCLE))
    schema_conn.execute(insert, (1, FOURTEENTH_ST_123))
    yield
    schema_conn.execute(
        "DELETE FROM route_pattern WHERE route_id = '1' AND direction = 'N' AND pattern_no = 9999"
    )


@pytest.fixture
def store(app_client, base_settings, redis_available):
    """The prediction store the app reads, under the app's own key prefix."""
    from app.predictions import PredictionStore

    client = redis.Redis.from_url(base_settings.redis_url, socket_connect_timeout=1)
    yield PredictionStore(client, app_client.settings.cache_prefix, 300)
    client.close()


# --- small helpers ---------------------------------------------------------------------------


def create(client: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post("/api/commutes", json=body)
    assert response.status_code in (200, 201), response.text
    return response.json()


def assert_refused(response, status: int = 422) -> None:
    assert response.status_code == status, response.text
    assert response.json()["detail"], "an error comes with a message"


def trip(trip_id: str, route_id: str, *stops: tuple[str, int | None, int | None]):
    from app.realtime import StopPrediction, TripPrediction

    return TripPrediction(trip_id, route_id, tuple(StopPrediction(*s) for s in stops))


# --- authentication and content type ---------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/commutes"),
        ("POST", "/api/commutes"),
        ("GET", "/api/commutes/1"),
        ("PUT", "/api/commutes/1"),
        ("DELETE", "/api/commutes/1"),
        ("GET", "/api/commutes/1/status"),
    ],
)
def test_every_commute_endpoint_needs_a_session(app_client, method, path):
    body = commute_body() if method in ("POST", "PUT") else None
    response = app_client.request(method, path, json=body, headers=JSON)
    assert response.status_code == 401


def test_a_forged_session_cookie_is_not_a_session(app_client):
    app_client.cookies.set("session", "not-a-signed-cookie")
    assert app_client.get("/api/commutes").status_code == 401


def test_after_logout_the_commutes_are_closed_again(alice):
    assert alice.get("/api/commutes").status_code == 200
    assert alice.post("/api/auth/logout", headers=JSON).status_code == 204
    assert alice.get("/api/commutes").status_code == 401


def test_post_must_be_json(alice):
    body = json.dumps(commute_body())
    as_text = alice.post("/api/commutes", content=body, headers={"content-type": "text/plain"})
    assert as_text.status_code == 415
    as_form = alice.post("/api/commutes", data={"name": "x"})
    assert as_form.status_code == 415
    assert alice.get("/api/commutes").json() == []  # nothing was created


def test_put_must_be_json(alice):
    commute = create(alice, commute_body(name="Before"))
    body = json.dumps(commute_body(name="After"))
    response = alice.put(
        f"/api/commutes/{commute['id']}", content=body, headers={"content-type": "text/plain"}
    )
    assert response.status_code == 415
    assert alice.get(f"/api/commutes/{commute['id']}").json()["name"] == "Before"


def test_json_with_a_charset_is_json(alice):
    response = alice.post(
        "/api/commutes",
        content=json.dumps(commute_body()),
        headers={"content-type": "application/json; charset=utf-8"},
    )
    assert response.status_code in (200, 201), response.text


# --- creating a commute ----------------------------------------------------------------------


def test_create_one_ride(alice):
    body = commute_body(name="Home to work", days=[1, 3, 5], leave_time="08:05", arrive_by="09:10")
    response = alice.post("/api/commutes", json=body)
    assert response.status_code in (200, 201), response.text
    out = response.json()
    assert COMMUTE_FIELDS <= out.keys()
    assert isinstance(out["id"], int)
    assert out["name"] == "Home to work"
    assert out["days"] == [1, 3, 5]
    assert (out["leave_time"], out["arrive_by"]) == ("08:05", "09:10")
    assert (out["start_walk_s"], out["end_walk_s"]) == (300, 240)
    assert (out["margin_s"], out["gap_s"]) == (420, 900)
    assert out["active"] is True
    assert cores(out["legs"]) == [ride_leg("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123, "S")]


def test_the_answer_is_what_get_returns_afterwards(alice):
    out = create(alice, commute_body())
    assert alice.get(f"/api/commutes/{out['id']}").json() == out


def test_the_commute_is_in_the_list(alice):
    out = create(alice, commute_body())
    assert alice.get("/api/commutes").json() == [out]


def test_each_create_makes_a_new_commute(alice):
    a = create(alice, commute_body(name="A"))
    b = create(alice, commute_body(name="B"))
    assert a["id"] != b["id"]
    assert {c["name"] for c in alice.get("/api/commutes").json()} == {"A", "B"}


def test_creating_a_commute_sends_no_message(app_client, users):
    alice = users.sign_in(app_client)
    create(alice, commute_body())
    assert app_client.notifier.calls == []  # type: ignore[attr-defined]


def test_an_inactive_commute_is_stored_as_inactive(alice):
    out = create(alice, commute_body(active=False))
    assert out["active"] is False
    assert alice.get(f"/api/commutes/{out['id']}").json()["active"] is False


def test_margin_and_gap_default_to_ten_minutes(alice):
    out = create(alice, minimal_body())
    assert out["margin_s"] == 600
    assert out["gap_s"] == 600
    stored = alice.get(f"/api/commutes/{out['id']}").json()
    assert (stored["margin_s"], stored["gap_s"]) == (600, 600)


def test_only_one_of_margin_and_gap_given(alice):
    out = create(alice, minimal_body() | {"margin_s": 90})
    assert (out["margin_s"], out["gap_s"]) == (90, 600)
    out = create(alice, minimal_body() | {"gap_s": 90})
    assert (out["margin_s"], out["gap_s"]) == (600, 90)


def test_the_outer_walks_and_active_have_defaults(alice):
    """Assumed from CommuteSpec (walks 0) and from a new commute being on; the spec is silent."""
    out = create(alice, minimal_body())
    assert (out["start_walk_s"], out["end_walk_s"]) == (0, 0)
    assert out["active"] is True


def test_the_earliest_and_latest_minutes_of_the_day(alice):
    out = create(alice, commute_body(leave_time="00:00", arrive_by="00:01"))
    assert (out["leave_time"], out["arrive_by"]) == ("00:00", "00:01")
    out = create(alice, commute_body(leave_time="23:58", arrive_by="23:59"))
    assert (out["leave_time"], out["arrive_by"]) == ("23:58", "23:59")


def test_arriving_one_minute_after_leaving_is_allowed(alice):
    out = create(alice, commute_body(leave_time="08:00", arrive_by="08:01"))
    assert out["arrive_by"] == "08:01"


@pytest.mark.parametrize("days", [[1], [7], [6, 7], [1, 2, 3, 4, 5, 6, 7]])
def test_days_one_to_seven_are_accepted(alice, days):
    assert create(alice, commute_body(days=days))["days"] == days


def test_zero_for_the_outer_walks_is_allowed(alice):
    out = create(alice, commute_body(start_walk_s=0, end_walk_s=0))
    assert (out["start_walk_s"], out["end_walk_s"]) == (0, 0)


def test_the_name_may_have_non_ascii_letters(alice):
    out = create(alice, commute_body(name="Café run ☕"))
    assert alice.get(f"/api/commutes/{out['id']}").json()["name"] == "Café run ☕"


# --- direction (spec 15.3) -------------------------------------------------------------------

# (route, from, to, direction). The direction is the N or S of the trips that call at the first
# station before the second. These are facts of the feed: on the 1, A, 7, L and 6 "S" is downtown
# or towards Canarsie and "N" the other way, but the 42 St shuttle (GS) runs its trips from Grand
# Central to Times Sq as "N", the reverse of what one might guess. That is why the data decides.
DIRECTIONS = [
    ("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123, "S"),
    ("1", FOURTEENTH_ST_123, COLUMBUS_CIRCLE, "N"),
    ("1", VAN_CORTLANDT, FOURTEENTH_ST_123, "S"),
    ("A", A_COLUMBUS_CIRCLE, A_FOURTEENTH, "S"),
    ("A", A_FOURTEENTH, A_COLUMBUS_CIRCLE, "N"),
    ("L", UNION_SQ_L, BEDFORD_L, "S"),
    ("L", BEDFORD_L, UNION_SQ_L, "N"),
    ("7", GRAND_CENTRAL_7, TIMES_SQ_7, "S"),
    ("7", TIMES_SQ_7, GRAND_CENTRAL_7, "N"),
    ("6", UNION_SQ_456, BROOKLYN_BRIDGE, "S"),
    ("6", BROOKLYN_BRIDGE, UNION_SQ_456, "N"),
    ("GS", GRAND_CENTRAL_GS, TIMES_SQ_GS, "N"),
    ("GS", TIMES_SQ_GS, GRAND_CENTRAL_GS, "S"),
]


@pytest.mark.parametrize(("route", "a", "b", "direction"), DIRECTIONS)
def test_the_direction_is_worked_out_from_the_picks(alice, route, a, b, direction):
    out = create(alice, commute_body([pick(route, a, b)]))
    assert cores(out["legs"]) == [ride_leg(route, a, b, direction)]
    stored = alice.get(f"/api/commutes/{out['id']}").json()
    assert cores(stored["legs"]) == [ride_leg(route, a, b, direction)]


@pytest.mark.parametrize(
    ("route", "a", "b"),
    [("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123), ("L", UNION_SQ_L, BEDFORD_L), ("7", "723", "725")],
)
def test_reversing_the_stations_flips_the_direction_letter(alice, route, a, b):
    forward = create(alice, commute_body([pick(route, a, b)]))["legs"][0]["direction"]
    backward = create(alice, commute_body([pick(route, b, a)]))["legs"][0]["direction"]
    assert {forward, backward} == {"N", "S"}


# --- walks between rides (spec 15.8) ---------------------------------------------------------


def _transfer_walks(out):
    return [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"]


def test_a_same_station_transfer_uses_the_official_time(alice):
    # The 1 to 59 St-Columbus Circle, then the 2 on from there: transfers.txt says 180 s.
    rides = [pick("1", TIMES_SQ_123, COLUMBUS_CIRCLE), pick("2", COLUMBUS_CIRCLE, LINCOLN_CENTER)]
    out = create(alice, commute_body(rides))
    assert cores(out["legs"]) == [
        ride_leg("1", TIMES_SQ_123, COLUMBUS_CIRCLE, "N"),
        walk_leg(180),
        ride_leg("2", COLUMBUS_CIRCLE, LINCOLN_CENTER, "N"),
    ]


def test_a_longer_same_station_transfer(alice):
    # 34 St-Penn Station is 300 s in transfers.txt, not the 120 s of the old constant.
    rides = [
        pick("1", COLUMBUS_CIRCLE, PENN_STATION_123),
        pick("2", PENN_STATION_123, FOURTEENTH_ST_123),
    ]
    assert _transfer_walks(create(alice, commute_body(rides))) == [300]


def test_a_same_station_transfer_is_never_shorter_than_the_floor(alice):
    # The 4 and the 6 change at Union Sq, and transfers.txt says 0 s (same platform). No change of
    # train takes no time at all, so the floor applies.
    rides = [
        pick("4", GRAND_CENTRAL_456, UNION_SQ_456),
        pick("6", UNION_SQ_456, BROOKLYN_BRIDGE),
    ]
    out = create(alice, commute_body(rides))
    assert MIN_TRANSFER_S == 60
    assert cores(out["legs"]) == [
        ride_leg("4", GRAND_CENTRAL_456, UNION_SQ_456, "S"),
        walk_leg(MIN_TRANSFER_S),
        ride_leg("6", UNION_SQ_456, BROOKLYN_BRIDGE, "S"),
    ]


def test_a_station_with_no_same_station_time_falls_back(alice):
    # 116 St has no row from itself to itself in transfers.txt.
    rides = [
        pick("3", HARLEM_135, HARLEM_116),
        pick("2", HARLEM_116, CENTRAL_PARK_NORTH),
    ]
    assert SAME_STATION_FALLBACK_WALK_S == 120
    assert _transfer_walks(create(alice, commute_body(rides))) == [SAME_STATION_FALLBACK_WALK_S]


def test_a_transfer_between_two_stations_uses_the_subway_transfer_time(alice):
    # 635 (4/5/6) to L03 (L) are two stations at Union Sq, linked by subway_transfer at 180 s.
    rides = [pick("6", FIFTY_NINTH_456, UNION_SQ_456), pick("L", UNION_SQ_L, BEDFORD_L)]
    out = create(alice, commute_body(rides))
    assert cores(out["legs"]) == [
        ride_leg("6", FIFTY_NINTH_456, UNION_SQ_456, "S"),
        walk_leg(180),
        ride_leg("L", UNION_SQ_L, BEDFORD_L, "S"),
    ]


def test_a_longer_transfer_between_two_stations(alice):
    # Times Sq on the 7 (725) to Times Sq on the shuttle (902) is 300 s in transfers.txt.
    rides = [pick("7", GRAND_CENTRAL_7, TIMES_SQ_7), pick("GS", TIMES_SQ_GS, GRAND_CENTRAL_GS)]
    out = create(alice, commute_body(rides))
    assert cores(out["legs"]) == [
        ride_leg("7", GRAND_CENTRAL_7, TIMES_SQ_7, "S"),
        walk_leg(300),
        ride_leg("GS", TIMES_SQ_GS, GRAND_CENTRAL_GS, "S"),
    ]


def test_three_rides_have_two_walks_in_order(alice):
    # 7 to Times Sq, 180 s to the 1 (725 to 127), 1 to 14 St, 300 s to the F (132 to D19), F on.
    rides = [
        pick("7", GRAND_CENTRAL_7, TIMES_SQ_7),
        pick("1", TIMES_SQ_123, FOURTEENTH_ST_123),
        pick("F", FOURTEENTH_ST_F, W4_ST_F),
    ]
    out = create(alice, commute_body(rides))
    expected = [
        ride_leg("7", GRAND_CENTRAL_7, TIMES_SQ_7, "S"),
        walk_leg(180),
        ride_leg("1", TIMES_SQ_123, FOURTEENTH_ST_123, "S"),
        walk_leg(300),
        ride_leg("F", FOURTEENTH_ST_F, W4_ST_F, "S"),
    ]
    assert cores(out["legs"]) == expected
    assert cores(alice.get(f"/api/commutes/{out['id']}").json()["legs"]) == expected


def test_a_same_station_walk_can_be_replaced(alice):
    rides = [
        pick("4", GRAND_CENTRAL_456, UNION_SQ_456),
        pick("6", UNION_SQ_456, BROOKLYN_BRIDGE, transfer_walk_s=45),
    ]
    out = create(alice, commute_body(rides))
    assert [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"] == [45]


def test_a_walk_between_two_stations_can_be_replaced(alice):
    rides = [
        pick("6", FIFTY_NINTH_456, UNION_SQ_456),
        pick("L", UNION_SQ_L, BEDFORD_L, transfer_walk_s=600),
    ]
    out = create(alice, commute_body(rides))
    assert [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"] == [600]


def test_a_replacement_of_zero_seconds_is_kept(alice):
    """Zero is a value, not an absent one: the walk stays, with no seconds."""
    rides = [
        pick("4", GRAND_CENTRAL_456, UNION_SQ_456),
        pick("6", UNION_SQ_456, BROOKLYN_BRIDGE, transfer_walk_s=0),
    ]
    out = create(alice, commute_body(rides))
    assert cores(out["legs"])[1] == walk_leg(0)
    assert len(out["legs"]) == 3


def test_a_replacement_applies_only_to_its_own_walk(alice):
    rides = [
        pick("7", GRAND_CENTRAL_7, TIMES_SQ_7),
        pick("1", TIMES_SQ_123, FOURTEENTH_ST_123),
        pick("F", FOURTEENTH_ST_F, W4_ST_F, transfer_walk_s=77),
    ]
    out = create(alice, commute_body(rides))
    assert [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"] == [180, 77]


def test_a_replacement_supplies_a_walk_that_is_not_known(alice):
    # From Van Cortlandt Park to Union Sq no walk is known, so only the user can supply it.
    rides = [
        pick("1", COLUMBUS_CIRCLE, VAN_CORTLANDT),
        pick("6", UNION_SQ_456, BROOKLYN_BRIDGE, transfer_walk_s=400),
    ]
    out = create(alice, commute_body(rides))
    assert cores(out["legs"]) == [
        ride_leg("1", COLUMBUS_CIRCLE, VAN_CORTLANDT, "N"),
        walk_leg(400),
        ride_leg("6", UNION_SQ_456, BROOKLYN_BRIDGE, "S"),
    ]


def test_a_proximity_link_gives_the_walk_when_there_is_no_transfer(
    start_app, users, proximity_link
):
    # The MTA data has no subway to subway proximity link (those pairs are never derived), so
    # the fallback is exercised with one added for the pair that has no subway_transfer.
    proximity_link(VAN_CORTLANDT, UNION_SQ_456, 777)
    client = start_app()
    alice = users.sign_in(client)
    rides = [pick("1", COLUMBUS_CIRCLE, VAN_CORTLANDT), pick("6", UNION_SQ_456, BROOKLYN_BRIDGE)]
    out = create(alice, commute_body(rides))
    assert [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"] == [777]


def test_a_subway_transfer_wins_over_a_proximity_link(start_app, users, proximity_link):
    proximity_link(UNION_SQ_456, UNION_SQ_L, 999)
    client = start_app()
    alice = users.sign_in(client)
    rides = [pick("6", FIFTY_NINTH_456, UNION_SQ_456), pick("L", UNION_SQ_L, BEDFORD_L)]
    out = create(alice, commute_body(rides))
    assert [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"] == [180]


def test_a_replacement_wins_over_a_proximity_link(start_app, users, proximity_link):
    proximity_link(VAN_CORTLANDT, UNION_SQ_456, 777)
    client = start_app()
    alice = users.sign_in(client)
    rides = [
        pick("1", COLUMBUS_CIRCLE, VAN_CORTLANDT),
        pick("6", UNION_SQ_456, BROOKLYN_BRIDGE, transfer_walk_s=30),
    ]
    out = create(alice, commute_body(rides))
    assert [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"] == [30]


# --- refusals --------------------------------------------------------------------------------


def refuses(alice: TestClient, body: dict[str, Any]) -> None:
    """A 422 with a message, and nothing stored."""
    assert_refused(alice.post("/api/commutes", json=body))
    assert alice.get("/api/commutes").json() == []


def test_an_unknown_route_is_refused(alice):
    refuses(alice, commute_body([pick("ZZ", COLUMBUS_CIRCLE, FOURTEENTH_ST_123)]))


def test_a_bus_route_is_refused(alice):
    # Q58 is a real route of the dataset, but only subway rides are allowed.
    refuses(alice, commute_body([pick("Q58", COLUMBUS_CIRCLE, FOURTEENTH_ST_123)]))


def test_an_unknown_from_station_is_refused(alice):
    refuses(alice, commute_body([pick("1", "NOPE", FOURTEENTH_ST_123)]))


def test_an_unknown_to_station_is_refused(alice):
    refuses(alice, commute_body([pick("1", COLUMBUS_CIRCLE, "NOPE")]))


def test_a_from_station_the_route_does_not_call_at_is_refused(alice):
    # Line 1 does not go to Union Sq on the L.
    refuses(alice, commute_body([pick("1", UNION_SQ_L, FOURTEENTH_ST_123)]))


def test_a_to_station_the_route_does_not_call_at_is_refused(alice):
    refuses(alice, commute_body([pick("1", COLUMBUS_CIRCLE, UNION_SQ_L)]))


def test_a_direction_no_train_runs_is_refused(alice):
    # Both are stations of the A, but on two branches: no A trip calls at one and then the other.
    refuses(alice, commute_body([pick("A", LEFFERTS, ROCKAWAY_PARK)]))
    refuses(alice, commute_body([pick("A", ROCKAWAY_PARK, LEFFERTS)]))


def test_the_same_station_twice_in_a_ride_is_refused(alice):
    refuses(alice, commute_body([pick("1", COLUMBUS_CIRCLE, COLUMBUS_CIRCLE)]))


def test_an_ambiguous_direction_is_refused(start_app, users, northbound_pattern_for_the_1):
    client = start_app()  # started after the pattern was added
    alice = users.sign_in(client)
    refuses(alice, commute_body([pick("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123)]))


def test_two_rides_with_no_known_walk_are_refused(alice):
    rides = [pick("1", COLUMBUS_CIRCLE, VAN_CORTLANDT), pick("6", UNION_SQ_456, BROOKLYN_BRIDGE)]
    refuses(alice, commute_body(rides))


def test_the_missing_walk_is_looked_up_from_the_end_of_the_first_ride(alice):
    # 640 to 101 is as unlinked as 101 to 635, and this order has the unlinked pair second.
    rides = [pick("6", UNION_SQ_456, BROOKLYN_BRIDGE), pick("1", VAN_CORTLANDT, COLUMBUS_CIRCLE)]
    refuses(alice, commute_body(rides))


def test_one_unknown_walk_among_three_rides_is_refused(alice):
    rides = [
        pick("7", GRAND_CENTRAL_7, TIMES_SQ_7),
        pick("1", TIMES_SQ_123, VAN_CORTLANDT),
        pick("6", UNION_SQ_456, BROOKLYN_BRIDGE),
    ]
    refuses(alice, commute_body(rides))


@pytest.mark.parametrize(
    ("leave", "arrive"), [("08:00", "08:00"), ("08:00", "07:59"), ("23:59", "00:00")]
)
def test_arrive_by_must_be_after_leave_time(alice, leave, arrive):
    refuses(alice, commute_body(leave_time=leave, arrive_by=arrive))


def test_no_rides_is_refused(alice):
    refuses(alice, commute_body([]))


def test_missing_rides_is_refused(alice):
    body = commute_body()
    del body["rides"]
    refuses(alice, body)


@pytest.mark.parametrize("missing", ["route_id", "from_station_id", "to_station_id"])
def test_a_ride_missing_a_field_is_refused(alice, missing):
    ride = pick("1", COLUMBUS_CIRCLE, FOURTEENTH_ST_123)
    del ride[missing]
    refuses(alice, commute_body([ride]))


def test_no_days_is_refused(alice):
    refuses(alice, commute_body(days=[]))


def test_missing_days_is_refused(alice):
    body = commute_body()
    del body["days"]
    refuses(alice, body)


@pytest.mark.parametrize("days", [[0], [8], [-1], [1, 2, 8], [0, 1], [100]])
def test_a_day_outside_one_to_seven_is_refused(alice, days):
    refuses(alice, commute_body(days=days))


BAD_TIMES = ["", "8", "abc", "24:00", "12:60", "1230", "12-30", "12:3", "99:99", "12:30pm"]


@pytest.mark.parametrize("bad", BAD_TIMES)
def test_a_bad_leave_time_is_refused(alice, bad):
    refuses(alice, commute_body(leave_time=bad, arrive_by="23:59"))


@pytest.mark.parametrize("bad", BAD_TIMES)
def test_a_bad_arrive_by_is_refused(alice, bad):
    refuses(alice, commute_body(leave_time="00:00", arrive_by=bad))


def test_missing_times_are_refused(alice):
    for field in ("leave_time", "arrive_by"):
        body = commute_body()
        del body[field]
        refuses(alice, body)


@pytest.mark.parametrize("field", ["start_walk_s", "end_walk_s"])
def test_a_negative_outer_walk_is_refused(alice, field):
    refuses(alice, commute_body(**{field: -1}))


def test_a_negative_transfer_walk_is_refused(alice):
    rides = [
        pick("4", GRAND_CENTRAL_456, UNION_SQ_456),
        pick("6", UNION_SQ_456, BROOKLYN_BRIDGE, transfer_walk_s=-1),
    ]
    refuses(alice, commute_body(rides))


def test_a_refused_update_leaves_the_commute_as_it_was(alice):
    out = create(alice, commute_body(name="Keep me"))
    for bad in (
        commute_body(name="Changed", days=[]),
        commute_body(name="Changed", rides=[pick("ZZ", "NOPE", "NOPE")]),
        commute_body(name="Changed", leave_time="09:00", arrive_by="08:00"),
    ):
        assert_refused(alice.put(f"/api/commutes/{out['id']}", json=bad))
    assert alice.get(f"/api/commutes/{out['id']}").json() == out


# --- reading, listing -------------------------------------------------------------------------


def test_the_list_is_empty_for_a_new_user(alice):
    response = alice.get("/api/commutes")
    assert response.status_code == 200
    assert response.json() == []


def test_the_list_holds_the_users_commutes_with_their_legs(alice):
    one = create(alice, commute_body(name="One"))
    two = create(
        alice,
        commute_body(
            [pick("4", GRAND_CENTRAL_456, UNION_SQ_456), pick("6", UNION_SQ_456, BROOKLYN_BRIDGE)],
            name="Two",
        ),
    )
    listed = {c["id"]: c for c in alice.get("/api/commutes").json()}
    assert listed == {one["id"]: one, two["id"]: two}
    assert len(listed[two["id"]]["legs"]) == 3


def test_a_second_user_does_not_see_the_first_users_commutes(alice, bob):
    mine = create(alice, commute_body(name="Mine"))
    assert bob.get("/api/commutes").json() == []
    theirs = create(bob, commute_body(name="Theirs"))
    assert [c["id"] for c in alice.get("/api/commutes").json()] == [mine["id"]]
    assert [c["id"] for c in bob.get("/api/commutes").json()] == [theirs["id"]]


def test_get_returns_one_commute(alice):
    out = create(alice, commute_body(name="Mine"))
    response = alice.get(f"/api/commutes/{out['id']}")
    assert response.status_code == 200
    assert response.json() == out


def test_get_of_a_missing_commute_is_404(alice):
    response = alice.get("/api/commutes/2000000000")
    assert response.status_code == 404


def test_get_of_another_users_commute_is_404(alice, bob):
    out = create(alice, commute_body())
    assert bob.get(f"/api/commutes/{out['id']}").status_code == 404
    assert alice.get(f"/api/commutes/{out['id']}").status_code == 200


# --- updating --------------------------------------------------------------------------------


def test_put_replaces_the_commute_and_its_rides(alice):
    out = create(
        alice,
        commute_body(
            [pick("4", GRAND_CENTRAL_456, UNION_SQ_456), pick("6", UNION_SQ_456, BROOKLYN_BRIDGE)]
        ),
    )
    assert len(out["legs"]) == 3
    new = commute_body(
        [pick("1", FOURTEENTH_ST_123, COLUMBUS_CIRCLE)],
        name="Evening",
        days=[2, 4],
        leave_time="17:30",
        arrive_by="18:45",
        start_walk_s=60,
        end_walk_s=0,
        margin_s=300,
        gap_s=480,
        active=False,
    )
    response = alice.put(f"/api/commutes/{out['id']}", json=new)
    assert response.status_code == 200, response.text
    changed = response.json()
    assert changed["id"] == out["id"]
    assert changed["name"] == "Evening"
    assert changed["days"] == [2, 4]
    assert (changed["leave_time"], changed["arrive_by"]) == ("17:30", "18:45")
    assert (changed["start_walk_s"], changed["end_walk_s"]) == (60, 0)
    assert (changed["margin_s"], changed["gap_s"]) == (300, 480)
    assert changed["active"] is False
    assert cores(changed["legs"]) == [ride_leg("1", FOURTEENTH_ST_123, COLUMBUS_CIRCLE, "N")]
    assert alice.get(f"/api/commutes/{out['id']}").json() == changed
    assert len(alice.get("/api/commutes").json()) == 1


def test_put_can_add_a_ride_and_fills_the_walk(alice):
    out = create(alice, commute_body())
    rides = [pick("4", GRAND_CENTRAL_456, UNION_SQ_456), pick("6", UNION_SQ_456, BROOKLYN_BRIDGE)]
    changed = alice.put(f"/api/commutes/{out['id']}", json=commute_body(rides)).json()
    assert [leg["kind"] for leg in changed["legs"]] == ["ride", "walk", "ride"]
    assert changed["legs"][1]["walk_s"] == MIN_TRANSFER_S


def test_put_leaves_other_commutes_alone(alice):
    a = create(alice, commute_body(name="A"))
    b = create(alice, commute_body(name="B"))
    alice.put(f"/api/commutes/{a['id']}", json=commute_body(name="A2"))
    assert alice.get(f"/api/commutes/{b['id']}").json() == b


def test_put_of_another_users_commute_is_404_and_changes_nothing(alice, bob):
    out = create(alice, commute_body(name="Mine"))
    response = bob.put(f"/api/commutes/{out['id']}", json=commute_body(name="Stolen"))
    assert response.status_code == 404
    assert alice.get(f"/api/commutes/{out['id']}").json() == out
    assert bob.get("/api/commutes").json() == []


def test_put_of_a_missing_commute_is_404(alice):
    response = alice.put("/api/commutes/2000000000", json=commute_body())
    assert response.status_code == 404


# --- deleting --------------------------------------------------------------------------------


def test_delete_removes_the_commute(alice):
    out = create(alice, commute_body())
    response = alice.delete(f"/api/commutes/{out['id']}", headers=JSON)
    assert response.status_code == 204
    assert response.content == b""
    assert alice.get(f"/api/commutes/{out['id']}").status_code == 404
    assert alice.get("/api/commutes").json() == []


def test_delete_twice_is_404_the_second_time(alice):
    out = create(alice, commute_body())
    assert alice.delete(f"/api/commutes/{out['id']}", headers=JSON).status_code == 204
    assert alice.delete(f"/api/commutes/{out['id']}", headers=JSON).status_code == 404


def test_delete_of_another_users_commute_is_404_and_removes_nothing(alice, bob):
    out = create(alice, commute_body())
    assert bob.delete(f"/api/commutes/{out['id']}", headers=JSON).status_code == 404
    assert alice.get(f"/api/commutes/{out['id']}").json() == out


def test_delete_of_a_missing_commute_is_404(alice):
    assert alice.delete("/api/commutes/2000000000", headers=JSON).status_code == 404


def test_delete_leaves_other_commutes_alone(alice):
    a = create(alice, commute_body(name="A"))
    b = create(alice, commute_body(name="B"))
    alice.delete(f"/api/commutes/{a['id']}", headers=JSON)
    assert [c["id"] for c in alice.get("/api/commutes").json()] == [b["id"]]


# --- status ----------------------------------------------------------------------------------


def two_ride_body(**over: Any) -> dict[str, Any]:
    """4 to Union Sq, a 60 s walk, then the 6: the stops are on the S platforms."""
    rides = [pick("4", GRAND_CENTRAL_456, UNION_SQ_456), pick("6", UNION_SQ_456, BROOKLYN_BRIDGE)]
    return commute_body(rides, **over)


def test_status_of_another_users_commute_is_404(alice, bob):
    out = create(alice, commute_body())
    assert bob.get(f"/api/commutes/{out['id']}/status").status_code == 404


def test_status_of_a_missing_commute_is_404(alice):
    assert alice.get("/api/commutes/2000000000/status").status_code == 404


def test_status_has_its_five_fields(alice):
    out = create(alice, commute_body())
    response = alice.get(f"/api/commutes/{out['id']}/status")
    assert response.status_code == 200
    assert {"status", "arrival", "slack_s", "leave_by", "legs"} <= response.json().keys()


def test_status_is_unknown_without_predictions(alice):
    out = create(alice, commute_body())
    status = alice.get(f"/api/commutes/{out['id']}/status").json()
    assert status["status"] == "unknown"
    assert status["arrival"] is None
    assert status["slack_s"] is None
    assert isinstance(status["legs"], list)


def test_status_is_unknown_when_no_prediction_is_for_the_route(alice, store):
    out = create(alice, commute_body())  # the 1, 59 St to 14 St, southbound
    store.replace(
        "123456s",
        [
            trip(
                "T2",
                "2",
                (f"{COLUMBUS_CIRCLE}S", FAR, FAR),
                (f"{FOURTEENTH_ST_123}S", FAR + 300, None),
            )
        ],
    )
    assert alice.get(f"/api/commutes/{out['id']}/status").json()["status"] == "unknown"


def test_status_is_unknown_when_the_trains_run_the_other_way(alice, store):
    """The commute rides S, so a train through the same stations on the N platforms is no use."""
    out = create(alice, commute_body())
    store.replace(
        "123456s",
        [
            trip(
                "T1",
                "1",
                (f"{COLUMBUS_CIRCLE}N", FAR, FAR),
                (f"{FOURTEENTH_ST_123}N", FAR + 300, None),
            )
        ],
    )
    assert alice.get(f"/api/commutes/{out['id']}/status").json()["status"] == "unknown"


def test_status_is_unknown_when_the_train_calls_at_the_stations_in_the_wrong_order(alice, store):
    out = create(alice, commute_body())
    store.replace(
        "123456s",
        [
            trip(
                "T1",
                "1",
                (f"{FOURTEENTH_ST_123}S", FAR, FAR),
                (f"{COLUMBUS_CIRCLE}S", FAR + 300, None),
            )
        ],
    )
    assert alice.get(f"/api/commutes/{out['id']}/status").json()["status"] == "unknown"


def test_the_reversed_commute_is_served_by_the_other_platforms(alice, store):
    """Reversing the stations flips the direction, so now it is the N platforms that count."""
    out = create(alice, commute_body([pick("1", FOURTEENTH_ST_123, COLUMBUS_CIRCLE)]))
    store.replace(
        "123456s",
        [
            trip(
                "T1",
                "1",
                (f"{FOURTEENTH_ST_123}N", FAR, FAR),
                (f"{COLUMBUS_CIRCLE}N", FAR + 300, FAR + 300),
            )
        ],
    )
    status = alice.get(f"/api/commutes/{out['id']}/status").json()
    assert status["status"] == "late"
    assert status["arrival"] == FAR + 300 + 240


def test_a_train_in_the_year_2100_makes_the_commute_late(alice, store):
    out = create(alice, commute_body(end_walk_s=240))
    store.replace(
        "123456s",
        [
            trip(
                "T1",
                "1",
                (f"{COLUMBUS_CIRCLE}S", FAR, FAR),
                (f"{FOURTEENTH_ST_123}S", FAR + 300, FAR + 330),
            )
        ],
    )
    status = alice.get(f"/api/commutes/{out['id']}/status").json()
    assert status["status"] == "late"
    assert status["arrival"] == FAR + 300 + 240  # the arrival at the platform, then the end walk
    assert status["slack_s"] < 0
    assert len(status["legs"]) == 1
    # No leave time up to an hour earlier gets there in time, so there is no leave-by to suggest.
    assert status["leave_by"] is None


@pytest.mark.parametrize(
    ("walk_s", "expected_end"),
    [
        # The 6 trains board 14 St-Union Sq at +719, +720 and +800 s after the 4 gets there.
        # A transfer walk of w seconds catches the first one that boards at or after +600 + w.
        (0, 1000),  # given by the user
        (60, 1000),  # worked out: Union Sq is 0 s in the data, so the 60 s floor applies
        (120, 1100),  # given by the user: +719 is missed by one second, +720 is caught
        (200, 1300),  # given by the user: +800 is caught exactly on the second
    ],
)
def test_the_walk_between_rides_decides_which_train_is_caught(alice, store, walk_s, expected_end):
    rides = [
        pick("4", GRAND_CENTRAL_456, UNION_SQ_456),
        pick(
            "6",
            UNION_SQ_456,
            BROOKLYN_BRIDGE,
            transfer_walk_s=None if walk_s == MIN_TRANSFER_S else walk_s,
        ),
    ]
    out = create(alice, commute_body(rides, end_walk_s=240))
    assert [leg["walk_s"] for leg in out["legs"] if leg["kind"] == "walk"] == [walk_s]
    store.replace(
        "123456s",
        [
            trip(
                "T4",
                "4",
                (f"{GRAND_CENTRAL_456}S", FAR, FAR),
                (f"{UNION_SQ_456}S", FAR + 600, None),
            ),
            trip(
                "T6a",
                "6",
                (f"{UNION_SQ_456}S", None, FAR + 719),
                (f"{BROOKLYN_BRIDGE}S", FAR + 1000, None),
            ),
            trip(
                "T6b",
                "6",
                (f"{UNION_SQ_456}S", None, FAR + 720),
                (f"{BROOKLYN_BRIDGE}S", FAR + 1100, None),
            ),
            trip(
                "T6c",
                "6",
                (f"{UNION_SQ_456}S", None, FAR + 800),
                (f"{BROOKLYN_BRIDGE}S", FAR + 1300, None),
            ),
        ],
    )
    status = alice.get(f"/api/commutes/{out['id']}/status").json()
    assert status["status"] == "late"
    assert status["arrival"] == FAR + expected_end + 240
    assert len(status["legs"]) == 3  # ride, walk, ride


def test_a_walk_between_two_stations_decides_which_train_is_caught(alice, store):
    # 6 to Union Sq, 180 s on foot to the L at the other Union Sq station, then the L.
    rides = [pick("6", FIFTY_NINTH_456, UNION_SQ_456), pick("L", UNION_SQ_L, BEDFORD_L)]
    out = create(alice, commute_body(rides, end_walk_s=0))
    store.replace(
        "123456s",
        [trip("T6", "6", (f"{FIFTY_NINTH_456}S", FAR, FAR), (f"{UNION_SQ_456}S", FAR + 600, None))],
    )
    store.replace(
        "l",
        [
            trip(
                "La", "L", (f"{UNION_SQ_L}S", None, FAR + 779), (f"{BEDFORD_L}S", FAR + 1000, None)
            ),
            trip(
                "Lb", "L", (f"{UNION_SQ_L}S", None, FAR + 780), (f"{BEDFORD_L}S", FAR + 1100, None)
            ),
        ],
    )
    status = alice.get(f"/api/commutes/{out['id']}/status").json()
    assert status["status"] == "late"
    assert status["arrival"] == FAR + 1100
