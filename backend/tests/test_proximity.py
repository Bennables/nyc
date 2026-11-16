import pytest

from app.proximity import (
    DETOUR_FACTOR,
    RADIUS_M,
    WALK_SPEED_MPS,
    Place,
    compute_links,
    haversine_m,
    walk_seconds,
)

LAT, LON = 40.75, -73.98
M_LAT = 1 / 111_195  # degrees of latitude per metre


def place(mode, id_, north_m=0.0, routes=("X",)):
    return Place(mode, id_, LAT + north_m * M_LAT, LON, frozenset(routes))


def pairs(links):
    return {(link.from_mode, link.from_id, link.to_mode, link.to_id) for link in links}


def test_haversine_known_distance():
    # One degree of latitude is ~111.2 km.
    assert haversine_m(40.0, -74.0, 41.0, -74.0) == pytest.approx(111_195, rel=1e-3)


def test_walk_time_uses_detour_and_speed():
    assert walk_seconds(120) == round(120 * DETOUR_FACTOR / WALK_SPEED_MPS)


def test_bus_stops_link_when_other_adds_a_route():
    a, b = place("bus", "a", 0, ("Q1",)), place("bus", "b", 100, ("Q2",))
    assert pairs(compute_links([a, b])) == {("bus", "a", "bus", "b"), ("bus", "b", "bus", "a")}


def test_no_link_when_other_stop_adds_no_route():
    same = place("bus", "a", 0, ("Q1",)), place("bus", "b", 50, ("Q1",))
    assert compute_links(list(same)) == []


def test_link_is_directional_when_route_sets_are_nested():
    small, big = place("bus", "small", 0, ("Q1",)), place("bus", "big", 50, ("Q1", "Q2"))
    # From the small stop you reach Q2 at the big one, but not the other way round.
    assert pairs(compute_links([small, big])) == {("bus", "small", "bus", "big")}


def test_bus_and_subway_always_link_both_ways():
    bus, sub = place("bus", "b", 0, ("Q1",)), place("subway", "s", 80, ("A",))
    assert pairs(compute_links([bus, sub])) == {
        ("bus", "b", "subway", "s"),
        ("subway", "s", "bus", "b"),
    }


def test_subway_to_subway_is_never_derived():
    a, b = place("subway", "a", 0, ("A",)), place("subway", "b", 40, ("B",))
    assert compute_links([a, b]) == []


def test_radius_is_inclusive_and_exact():
    a = place("bus", "a", 0, ("Q1",))
    inside, outside = (
        place("bus", "in", RADIUS_M - 2, ("Q2",)),
        place("bus", "out", RADIUS_M + 5, ("Q3",)),
    )
    found = pairs(compute_links([a, inside, outside]))
    assert ("bus", "a", "bus", "in") in found
    assert ("bus", "a", "bus", "out") not in found


def test_neighbours_across_grid_cell_boundaries_are_found():
    # Choose two points straddling a cell edge (0.002 degrees of latitude).
    edge = round(LAT / 0.002) * 0.002
    a = Place("bus", "a", edge - 0.0003, LON, frozenset({"Q1"}))
    b = Place("bus", "b", edge + 0.0003, LON, frozenset({"Q2"}))
    assert ("bus", "a", "bus", "b") in pairs(compute_links([a, b]))


def test_link_carries_distance_and_walk_time():
    (link, _) = compute_links([place("bus", "a", 0, ("Q1",)), place("bus", "b", 100, ("Q2",))])
    assert link.distance_m == pytest.approx(100, abs=0.5)
    assert link.walk_seconds == walk_seconds(link.distance_m)


def test_no_self_links_for_coincident_stops():
    a, b = place("bus", "a", 0, ("Q1",)), place("bus", "b", 0, ("Q2",))
    assert pairs(compute_links([a, b])) == {("bus", "a", "bus", "b"), ("bus", "b", "bus", "a")}
