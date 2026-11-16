"""Loader rules for bus feeds, checked on tiny synthetic feeds."""

import logging

import pytest

from app.gtfs import bus_group, load_dataset, parse_bus_feed

from .feeds import bus_feed, subway_feed

BUS = "3"
SHUTTLE = "711"


def test_routes_without_trips_and_shuttles_are_skipped(tmp_path):
    feed = bus_feed(
        tmp_path, "a",
        routes=[("Q1", BUS), ("Q2", BUS), ("L90", SHUTTLE)],  # Q2 has no trips; L90 is a shuttle
        trips=[("Q1", "t1", "s1"), ("L90", "t2", "s2")],
        stops=[("1", "MAIN ST", 40.7, -73.9), ("2", "SHUTTLE STOP", 40.8, -73.9)],
        times=[("t1", "1"), ("t2", "2")],
    )  # fmt: skip
    parsed = parse_bus_feed(feed)
    assert set(parsed.routes) == {"Q1"}
    assert set(parsed.stops) == {"1"}  # the stop only a shuttle used is dropped
    assert {line.route_id for line in parsed.lines} == {"Q1"}


def test_shared_stop_takes_first_feeds_record_and_unions_routes(tmp_path):
    nyct = bus_feed(
        tmp_path, "nyct", routes=[("M1", BUS)], trips=[("M1", "t1", "s1")],
        stops=[("9", "E 23 ST/1 AV", 40.7373, -73.9794)], times=[("t1", "9")],
    )  # fmt: skip
    busco = bus_feed(
        tmp_path, "busco", routes=[("BM1", BUS)], trips=[("BM1", "t1", "s1")],
        stops=[("9", "E 23 ST / 1 AV", 40.7370, -73.9790), ("8", "ONLY BUSCO", 40.6, -73.9)],
        times=[("t1", "9"), ("t1", "8")],
    )  # fmt: skip
    ds = load_dataset(subway_feed(tmp_path), [nyct, busco], workers=1)
    shared = ds.bus_stops["9"]
    assert (shared.name, shared.lat, shared.lon) == ("E 23 St/1 Av", 40.7373, -73.9794)
    assert set(shared.route_ids) == {"M1", "BM1"}
    assert ds.bus_stops["8"].route_ids == ("BM1",)
    # Priority is the order given, not alphabetical.
    swapped = load_dataset(subway_feed(tmp_path / "x"), [busco, nyct], workers=1)
    assert swapped.bus_stops["9"].name == "E 23 St / 1 Av"


def test_same_trip_ids_in_different_feeds_do_not_mix(tmp_path):
    a = bus_feed(tmp_path, "a", routes=[("Q1", BUS)], trips=[("Q1", "t1", "s1")],
                 stops=[("1", "ONE", 40.7, -73.9)], times=[("t1", "1")])  # fmt: skip
    b = bus_feed(tmp_path, "b", routes=[("Q2", BUS)], trips=[("Q2", "t1", "s1")],
                 stops=[("2", "TWO", 40.8, -73.9)], times=[("t1", "2")])  # fmt: skip
    ds = load_dataset(subway_feed(tmp_path), [a, b], workers=1)
    assert ds.bus_stops["1"].route_ids == ("Q1",) and ds.bus_stops["2"].route_ids == ("Q2",)


def test_routes_are_grouped_and_ordered(tmp_path):
    ids = ["X27", "SIM3", "S40", "M10", "M2", "M14A+", "Q10", "Q6", "BXM1", "BM1", "ZZ9"]
    feed = bus_feed(
        tmp_path, "a", routes=[(r, BUS) for r in ids],
        trips=[(r, f"t-{r}", f"s-{r}") for r in ids],
        stops=[("1", "ONE", 40.7, -73.9)], times=[(f"t-{r}", "1") for r in ids],
    )  # fmt: skip
    ds = load_dataset(subway_feed(tmp_path), [feed], workers=1)
    bus = sorted((r for r in ds.routes.values() if r.mode == "bus"), key=lambda r: r.sort_order)
    assert [(r.id, r.group) for r in bus] == [
        ("M2", "Manhattan local"), ("M10", "Manhattan local"), ("M14A+", "Manhattan local"),
        ("Q6", "Queens local"), ("Q10", "Queens local"),
        ("BXM1", "Bronx express"),
        ("BM1", "Brooklyn express"), ("X27", "Brooklyn express"),
        ("S40", "Staten Island local"),
        ("SIM3", "Staten Island express"),
        ("ZZ9", "Other bus"),
    ]  # fmt: skip
    assert ds.routes["A"].sort_order < bus[0].sort_order  # subway first
    assert len({r.sort_order for r in ds.routes.values()}) == len(ds.routes)


def test_unknown_route_prefix_is_listed_last_with_a_warning(tmp_path, caplog):
    feed = bus_feed(tmp_path, "a", routes=[("ZZ9", BUS)], trips=[("ZZ9", "t", "s")],
                    stops=[("1", "ONE", 40.7, -73.9)], times=[("t", "1")])  # fmt: skip
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        ds = load_dataset(subway_feed(tmp_path), [feed], workers=1)
    assert ds.routes["ZZ9"].group == "Other bus"
    assert "ZZ9" in caplog.text


@pytest.mark.parametrize(
    ("route_id", "group"),
    [("Q58", "Queens local"), ("QM63", "Queens express"), ("BX12+", "Bronx local"),
     ("B100", "Brooklyn local"), ("M60", "Manhattan local"), ("SIM1C", "Staten Island express"),
     ("X38", "Brooklyn express"), ("???", "Other bus")],
)  # fmt: skip
def test_bus_group(route_id, group):
    assert bus_group(route_id)[0] == group


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # plain
        {
            "eol": "\r\n"
        },  # Windows line endings, so stop_id (a middle column) is clean but lines end \r\n
        {"quote_times": True},  # every field quoted: forces the csv fallback
    ],
    ids=["plain", "crlf", "quoted"],
)
def test_stop_times_formats_give_the_same_answer(tmp_path, kwargs):
    feed = bus_feed(
        tmp_path, "a", routes=[("Q1", BUS), ("Q2", BUS)],
        trips=[("Q1", "t1", "s1"), ("Q1", "t2", "s1"), ("Q2", "t3", "s2")],
        stops=[("1", "ONE", 40.7, -73.9), ("2", "TWO", 40.71, -73.9), ("3", "THREE", 40.72, -73.9)],
        times=[("t1", "1"), ("t1", "2"), ("t2", "2"), ("t2", "3"), ("t3", "3")],
        **kwargs,
    )  # fmt: skip
    parsed = parse_bus_feed(feed)
    assert {s: sorted(r) for s, r in parsed.stop_routes.items()} == {
        "1": ["Q1"], "2": ["Q1"], "3": ["Q1", "Q2"],
    }  # fmt: skip


def test_stop_times_with_stop_id_in_the_last_column_and_trailing_blank_line(tmp_path):
    feed = bus_feed(tmp_path, "a", routes=[("Q1", BUS)], trips=[("Q1", "t1", "s1")],
                    stops=[("1", "ONE", 40.7, -73.9), ("2", "TWO", 40.8, -73.9)],
                    times=[("t1", "1"), ("t1", "2")], eol="\r\n")  # fmt: skip
    (feed / "stop_times.txt").write_text("trip_id,stop_id\r\nt1,1\r\nt1,2\r\n\r\n")
    assert set(parse_bus_feed(feed).stop_routes) == {"1", "2"}


def test_stop_times_with_an_unknown_trip_is_an_error(tmp_path):
    feed = bus_feed(tmp_path, "a", routes=[("Q1", BUS)], trips=[("Q1", "t1", "s1")],
                    stops=[("1", "ONE", 40.7, -73.9)], times=[("ghost", "1")])  # fmt: skip
    with pytest.raises(ValueError, match="unknown trip 'ghost'"):
        parse_bus_feed(feed)


def test_route_id_clash_with_the_subway_is_refused(tmp_path):
    feed = bus_feed(tmp_path, "a", routes=[("A", BUS)], trips=[("A", "t1", "s1")],
                    stops=[("1", "ONE", 40.7, -73.9)], times=[("t1", "1")])  # fmt: skip
    with pytest.raises(ValueError, match="collide"):
        load_dataset(subway_feed(tmp_path), [feed], workers=1)


def test_parallel_and_serial_loads_agree(tmp_path):
    feeds = [
        bus_feed(tmp_path, f"f{i}", routes=[(f"Q{i}", BUS)], trips=[(f"Q{i}", "t", "s")],
                 stops=[(str(i), f"STOP {i}", 40.7 + i / 100, -73.9)], times=[("t", str(i))])
        for i in range(1, 4)
    ]  # fmt: skip
    subway = subway_feed(tmp_path)
    serial = load_dataset(subway, feeds, workers=1)
    parallel = load_dataset(subway, feeds, workers=3)
    assert serial.routes == parallel.routes
    assert serial.bus_stops == parallel.bus_stops
    assert serial.lines == parallel.lines


def test_missing_bus_feed_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_dataset(subway_feed(tmp_path), [tmp_path / "nope"], workers=1)
