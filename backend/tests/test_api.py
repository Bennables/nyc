import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture(scope="module")
def client(loaded_settings):
    with TestClient(create_app(loaded_settings)) as c:
        yield c


def test_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}


def test_routes(client):
    routes = client.get("/api/routes").json()
    subway = [r for r in routes if r["mode"] == "subway"]
    bus = [r for r in routes if r["mode"] == "bus"]
    assert len(subway) == 29
    assert len(bus) > 300  # the five borough feeds plus the MTA Bus Company feed
    assert [r["id"] for r in routes][:3] == ["A", "C", "E"]
    assert {r["id"] for r in routes if r["is_express_variant"]} == {"FX", "6X", "7X"}
    assert all(r["color"].startswith("#") for r in routes)
    modes = [r["mode"] for r in routes]
    assert modes == sorted(modes, key=["subway", "bus"].index)  # subway first, then bus
    assert len({r["id"] for r in routes}) == len(routes)


def test_bus_routes_grouped_and_ordered(client):
    bus = [r for r in client.get("/api/routes").json() if r["mode"] == "bus"]
    groups = list(dict.fromkeys(r["group"] for r in bus))
    assert groups == [
        "Manhattan local", "Queens local", "Queens express", "Bronx local", "Bronx express",
        "Brooklyn local", "Brooklyn express", "Staten Island local", "Staten Island express",
    ]  # fmt: skip
    queens = [r["short_name"] for r in bus if r["group"] == "Queens local"]
    assert queens.index("Q6") < queens.index("Q10")  # natural, not lexical, order
    ids = {r["id"] for r in bus}
    assert {"Q58", "M15", "S79+", "SIM1C", "X27", "BXM1", "B100"} <= ids  # one from each feed
    assert not [r for r in bus if "shuttle" in r["long_name"].lower()]  # shuttles are skipped


def test_stations_geojson(client):
    fc = client.get("/api/stations").json()
    assert len(fc["features"]) == 496
    for f in fc["features"]:
        assert f["properties"]["route_ids"], f["properties"]["id"]
        lon, lat = f["geometry"]["coordinates"]
        assert -74.3 < lon < -73.7 and 40.4 < lat < 41.0


def test_bus_stops(client):
    fc = client.get("/api/bus/stops").json()
    assert len(fc["features"]) > 10_000
    assert len({f["id"] for f in fc["features"]}) == len(fc["features"])  # merged, no duplicates
    bus_ids = {r["id"] for r in client.get("/api/routes").json() if r["mode"] == "bus"}
    for f in fc["features"]:
        assert f["properties"]["route_ids"], f["properties"]["id"]
        assert set(f["properties"]["route_ids"]) <= bus_ids
    assert "Grand Concourse/E 161 St" in {f["properties"]["name"] for f in fc["features"]}


def test_lines(client):
    fc = client.get("/api/lines").json()
    routes = {r["id"]: r["mode"] for r in client.get("/api/routes").json()}
    assert {f["properties"]["route_id"] for f in fc["features"]} == set(routes)
    assert all(
        f["properties"]["mode"] == routes[f["properties"]["route_id"]] for f in fc["features"]
    )
    assert all(len(f["geometry"]["coordinates"]) >= 2 for f in fc["features"])


def test_station_detail_has_official_transfers(client):
    # Times Sq-42 St (127) connects to Port Authority (A27) among others.
    s = client.get("/api/stations/127").json()
    assert s["name"] == "Times Sq-42 St"
    assert {"A27", "725", "902", "R16"} <= {t["station_id"] for t in s["transfers"]}
    assert all(t["station_name"] and t["route_ids"] for t in s["transfers"])


def test_official_transfers_are_symmetric(client):
    ids = [f["id"] for f in client.get("/api/stations").json()["features"]]
    links = {
        (sid, t["station_id"])
        for sid in ids
        for t in client.get(f"/api/stations/{sid}").json()["transfers"]
    }
    assert links
    assert {(b, a) for a, b in links} == links


def test_station_nearby_links_bus_stops_with_walk_times(client):
    # Euclid Av (A55) has a bus stop only metres away.
    s = client.get("/api/stations/A55").json()
    assert s["nearby"], "expected nearby bus stops"
    first = s["nearby"][0]
    assert first["mode"] == "bus" and first["distance_m"] < 10
    assert first["min_transfer_time"] == round(first["distance_m"] * 1.3 / 1.2)
    assert first["route_ids"]
    assert [n["distance_m"] for n in s["nearby"]] == sorted(n["distance_m"] for n in s["nearby"])
    # Stations never get derived links to other stations: official transfers cover that.
    assert all(n["mode"] == "bus" for n in s["nearby"])


def test_bus_stop_nearby_round_trips_to_station(client):
    s = client.get("/api/stations/A55").json()
    stop_id = s["nearby"][0]["id"]
    stop = client.get(f"/api/bus/stops/{stop_id}").json()
    assert stop["id"] == stop_id and stop["route_ids"]
    assert "A55" in {n["id"] for n in stop["nearby"] if n["mode"] == "subway"}


def test_bus_nearby_only_adds_routes(client):
    stops = client.get("/api/bus/stops").json()["features"]
    checked = 0
    for f in stops:
        stop = client.get(f"/api/bus/stops/{f['id']}").json()
        for n in stop["nearby"]:
            assert set(n["route_ids"]) - set(stop["route_ids"]), (stop["id"], n["id"])
            assert n["distance_m"] <= 150
            checked += 1
        if checked > 200:
            break
    assert checked > 0


def test_unknown_ids_404(client):
    assert client.get("/api/stations/nope").status_code == 404
    assert client.get("/api/bus/stops/nope").status_code == 404


@pytest.mark.parametrize("path", ["/api/routes", "/api/stations", "/api/bus/stops", "/api/lines"])
def test_cached_endpoints_revalidate_with_etag(client, path):
    first = client.get(path)
    assert first.headers["cache-control"] == "no-cache"
    etag = first.headers["etag"]
    again = client.get(path, headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.content == b""
    assert client.get(path, headers={"If-None-Match": 'W/"different"'}).status_code == 200


def test_detail_endpoints_are_not_cached_by_browsers(client):
    assert client.get("/api/stations/127").headers["cache-control"] == "no-cache"
    assert client.get("/api/stations/A55").json()["nearby"]
