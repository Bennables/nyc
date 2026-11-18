import math

import psycopg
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


def test_summary_counts(client):
    summary = client.get("/api/summary").json()
    assert summary["subway_routes"] == 29 and summary["subway_stations"] == 496
    assert summary["bus_routes"] > 300 and summary["bus_stops"] > 10_000


def test_subway_lines_only_contain_subway_routes(client):
    fc = client.get("/api/subway/lines").json()
    routes = {r["id"]: r["mode"] for r in client.get("/api/routes").json()}
    assert {f["properties"]["route_id"] for f in fc["features"]} == {
        r for r, mode in routes.items() if mode == "subway"
    }
    assert all(f["properties"]["mode"] == "subway" for f in fc["features"])
    assert all(len(f["geometry"]["coordinates"]) >= 2 for f in fc["features"])


def test_the_old_all_at_once_endpoints_are_gone(client):
    assert client.get("/api/lines").status_code == 404
    assert client.get("/api/bus/stops").status_code in (404, 405)


def test_bus_route_line_returns_only_that_route(client):
    fc = client.get("/api/bus/routes/Q58/line").json()
    assert fc["features"], "Q58 should have at least one line"
    for f in fc["features"]:
        assert f["properties"]["route_id"] == "Q58" and f["properties"]["mode"] == "bus"
        assert f["properties"]["color"].startswith("#")
        assert len(f["geometry"]["coordinates"]) >= 2


def test_bus_route_line_rejects_subway_and_unknown_routes(client):
    assert client.get("/api/bus/routes/A/line").status_code == 404  # a subway route
    assert client.get("/api/bus/routes/nope/line").status_code == 404


def test_bus_group_lines_cover_every_route_in_the_group(client):
    routes = client.get("/api/routes").json()
    group = "Queens local"
    expected = {r["id"] for r in routes if r["group"] == group}
    assert expected
    fc = client.get(f"/api/bus/groups/{group}/lines").json()
    assert {f["properties"]["route_id"] for f in fc["features"]} == expected
    assert all(f["properties"]["mode"] == "bus" for f in fc["features"])


def test_bus_group_lines_reject_subway_and_unknown_groups(client):
    routes = client.get("/api/routes").json()
    subway_group = next(r["group"] for r in routes if r["id"] == "A")
    assert client.get(f"/api/bus/groups/{subway_group}/lines").status_code == 404
    assert client.get("/api/bus/groups/nope/lines").status_code == 404


def _cells(loaded_settings):
    """Every grid cell that holds bus stops, read straight from the database."""
    with psycopg.connect(
        loaded_settings.database_url, options=f"-c search_path={loaded_settings.db_schema}"
    ) as conn:
        return conn.execute("SELECT DISTINCT cell_x, cell_y FROM bus_stop ORDER BY 1, 2").fetchall()


def test_bus_cells_cover_every_stop_exactly_once(client, loaded_settings):
    cells = _cells(loaded_settings)
    assert 20 < len(cells) < 300  # roughly 60 cells hold all of New York's stops
    bus_ids = {r["id"] for r in client.get("/api/routes").json() if r["mode"] == "bus"}
    seen: dict[str, tuple[int, int]] = {}
    for cx, cy in cells:
        fc = client.get(f"/api/bus/stops/cells/{cx}/{cy}").json()
        assert fc["features"], f"cell {cx},{cy} was listed but came back empty"
        for f in fc["features"]:
            sid = f["properties"]["id"]
            assert sid not in seen, f"stop {sid} appears in two cells"
            seen[sid] = (cx, cy)
            lon, lat = f["geometry"]["coordinates"]
            # The browser works out cells with this same formula, so it must match exactly.
            assert (math.floor(lon * 20), math.floor(lat * 20)) == (cx, cy)
            assert f["properties"]["route_ids"], sid
            assert set(f["properties"]["route_ids"]) <= bus_ids
    assert len(seen) == client.get("/api/summary").json()["bus_stops"]


def test_cell_outside_the_service_area_is_empty(client):
    fc = client.get("/api/bus/stops/cells/0/0").json()
    assert fc == {"type": "FeatureCollection", "features": []}
    assert client.get("/api/bus/stops/cells/not-a-number/0").status_code == 422


def test_empty_cell_inside_the_service_area_is_empty(client, loaded_settings):
    cells = set(_cells(loaded_settings))
    xs, ys = [c[0] for c in cells], [c[1] for c in cells]
    gap = next(
        (x, y)
        for x in range(min(xs), max(xs) + 1)
        for y in range(min(ys), max(ys) + 1)
        if (x, y) not in cells
    )
    assert client.get(f"/api/bus/stops/cells/{gap[0]}/{gap[1]}").json()["features"] == []


def _batch(client, cells):
    return client.get(
        "/api/bus/stops/cells", params={"cells": ",".join(f"{x}:{y}" for x, y in cells)}
    )


def test_batch_of_cells_matches_the_single_cell_answers(client, loaded_settings):
    cells = _cells(loaded_settings)
    gap = (min(c[0] for c in cells), min(c[1] for c in cells) - 1)  # in the area, no stops
    asked = [*cells[:8], gap, (0, 0)]  # real cells, an empty one and one outside the area
    res = _batch(client, asked)
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/json"
    body = res.json()
    assert list(body) == ["cells"]
    assert list(body["cells"]) == [f"{x}:{y}" for x, y in asked]  # all of them, in order
    for x, y in asked:
        assert body["cells"][f"{x}:{y}"] == client.get(f"/api/bus/stops/cells/{x}/{y}").json()
    assert body["cells"][f"{gap[0]}:{gap[1]}"]["features"] == []
    assert body["cells"]["0:0"]["features"] == []


def test_batch_of_cells_covers_every_stop_exactly_once(client, loaded_settings):
    cells = _cells(loaded_settings)
    seen: set[str] = set()
    for i in range(0, len(cells), 40):  # the most one request may ask for
        for fc in _batch(client, cells[i : i + 40]).json()["cells"].values():
            ids = {f["properties"]["id"] for f in fc["features"]}
            assert not ids & seen
            seen |= ids
    assert len(seen) == client.get("/api/summary").json()["bus_stops"]


def test_batch_of_cells_ignores_repeats_and_negative_cells(client):
    body = client.get("/api/bus/stops/cells", params={"cells": "-1480:813,-1480:813, 5:-6"}).json()
    assert list(body["cells"]) == ["-1480:813", "5:-6"]


def test_batch_of_cells_revalidates_with_an_etag(client, loaded_settings):
    cells = _cells(loaded_settings)[:3]
    first = _batch(client, cells)
    again = client.get(
        "/api/bus/stops/cells",
        params={"cells": ",".join(f"{x}:{y}" for x, y in cells)},
        headers={"If-None-Match": first.headers["etag"]},
    )
    assert again.status_code == 304 and again.content == b""


@pytest.mark.parametrize(
    "cells",
    ["", "1", "1:", ":2", "a:b", "1:2:3", "1:2,", "1.5:2", ",".join(f"{i}:0" for i in range(41))],
)
def test_batch_of_cells_rejects_bad_input(client, cells):
    assert client.get("/api/bus/stops/cells", params={"cells": cells}).status_code == 422


def test_batch_of_cells_requires_the_cells_parameter(client):
    assert client.get("/api/bus/stops/cells").status_code == 422


def test_stop_search_finds_by_name_and_puts_prefix_matches_first(client):
    hits = client.get("/api/search/stops", params={"q": "jamaica"}).json()
    assert 0 < len(hits) <= 8
    assert all("jamaica" in h["name"].lower() for h in hits)
    starts = [h["name"].lower().startswith("jamaica") for h in hits]
    assert starts == sorted(starts, reverse=True)  # names starting with it come first
    first = hits[0]
    assert set(first) == {"id", "name", "lat", "lon", "route_ids"} and first["route_ids"]
    assert client.get("/api/search/stops", params={"q": "JAMAICA"}).json() == hits  # any case


def test_stop_search_limit_and_validation(client):
    assert len(client.get("/api/search/stops", params={"q": "av", "limit": 3}).json()) == 3
    assert client.get("/api/search/stops", params={"q": "a"}).status_code == 422  # too short
    assert client.get("/api/search/stops", params={"q": "av", "limit": 0}).status_code == 422
    assert client.get("/api/search/stops", params={"q": "av", "limit": 99}).status_code == 422


def test_stop_search_treats_wildcards_as_text(client):
    assert client.get("/api/search/stops", params={"q": "%%"}).json() == []
    assert client.get("/api/search/stops", params={"q": "__"}).json() == []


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
    assert 40.4 < first["lat"] < 41.0 and -74.3 < first["lon"] < -73.7  # so the map can draw it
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
    assert (stop["lat"], stop["lon"]) == (s["nearby"][0]["lat"], s["nearby"][0]["lon"])
    assert "A55" in {n["id"] for n in stop["nearby"] if n["mode"] == "subway"}


def test_bus_nearby_only_adds_routes(client):
    stops = client.get("/api/search/stops", params={"q": "av", "limit": 20}).json()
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


@pytest.mark.parametrize(
    "path",
    [
        "/api/routes",
        "/api/stations",
        "/api/summary",
        "/api/subway/lines",
        "/api/bus/routes/Q58/line",
        "/api/bus/groups/Queens local/lines",
    ],
)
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
