from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_BUS_DIR, DEFAULT_GTFS_DIR, create_app

pytestmark = pytest.mark.skipif(
    not (DEFAULT_GTFS_DIR / "stops.txt").is_file(), reason="gtfs_subway/ feed not present"
)


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app(Path(DEFAULT_GTFS_DIR), Path(DEFAULT_BUS_DIR))) as c:
        yield c


def test_routes(client):
    routes = client.get("/api/routes").json()
    subway = [r for r in routes if r["mode"] == "subway"]
    assert len(subway) == 29
    assert [r["id"] for r in routes][:3] == ["A", "C", "E"]
    assert {r["id"] for r in routes if r["is_express_variant"]} == {"FX", "6X", "7X"}
    assert all(r["color"].startswith("#") for r in routes)


def test_stations_geojson(client):
    fc = client.get("/api/stations").json()
    assert len(fc["features"]) == 496
    for f in fc["features"]:
        assert f["properties"]["route_ids"], f["properties"]["id"]
        lon, lat = f["geometry"]["coordinates"]
        assert -74.3 < lon < -73.7 and 40.4 < lat < 41.0


def test_station_detail_includes_transfers(client):
    # Times Sq-42 St (127) connects to Port Authority (A27) among others.
    s = client.get("/api/stations/127").json()
    assert s["name"] == "Times Sq-42 St"
    assert {"A27", "725", "902", "R16"} <= {t["station_id"] for t in s["transfers"]}
    assert all(t["station_name"] for t in s["transfers"])


def test_transfers_are_symmetric(client):
    ids = [f["id"] for f in client.get("/api/stations").json()["features"]]
    links = {
        (sid, t["station_id"])
        for sid in ids
        for t in client.get(f"/api/stations/{sid}").json()["transfers"]
    }
    assert links
    assert {(b, a) for a, b in links} == links


def test_unknown_station_404(client):
    assert client.get("/api/stations/nope").status_code == 404


def test_lines(client):
    fc = client.get("/api/lines").json()
    route_ids = {f["properties"]["route_id"] for f in fc["features"]}
    assert route_ids == {r["id"] for r in client.get("/api/routes").json()}
    by_mode = {r["id"]: r["mode"] for r in client.get("/api/routes").json()}
    assert all(
        f["properties"]["mode"] == by_mode[f["properties"]["route_id"]] for f in fc["features"]
    )
    assert all(len(f["geometry"]["coordinates"]) >= 2 for f in fc["features"])


bus_only = pytest.mark.skipif(
    not (DEFAULT_BUS_DIR / "stops.txt").is_file(), reason="gtfs_busco/ feed not present"
)


@bus_only
def test_bus_routes_grouped_and_ordered(client):
    routes = client.get("/api/routes").json()
    bus = [r for r in routes if r["mode"] == "bus"]
    assert len(bus) == 92
    modes = [r["mode"] for r in routes]
    assert modes == sorted(modes, key=["subway", "bus"].index)  # subway first, then bus
    assert len({r["id"] for r in routes}) == len(routes)
    groups = list(dict.fromkeys(r["group"] for r in bus))
    assert groups == [
        "Queens local", "Queens express", "Bronx local", "Bronx express",
        "Brooklyn local", "Brooklyn express",
    ]  # fmt: skip
    queens = [r["short_name"] for r in bus if r["group"] == "Queens local"]
    assert queens.index("Q6") < queens.index("Q10")  # natural, not lexical, order


@bus_only
def test_bus_stops(client):
    fc = client.get("/api/bus/stops").json()
    assert len(fc["features"]) == 2758
    route_ids = {r["id"] for r in client.get("/api/routes").json() if r["mode"] == "bus"}
    for f in fc["features"]:
        assert f["properties"]["route_ids"], f["properties"]["id"]
        assert set(f["properties"]["route_ids"]) <= route_ids
    names = {f["properties"]["name"] for f in fc["features"]}
    assert "Grand Concourse/E 161 St" in names


def test_bus_feed_is_optional(tmp_path):
    with TestClient(create_app(Path(DEFAULT_GTFS_DIR), tmp_path)) as c:
        assert {r["mode"] for r in c.get("/api/routes").json()} == {"subway"}
        assert c.get("/api/bus/stops").json()["features"] == []
