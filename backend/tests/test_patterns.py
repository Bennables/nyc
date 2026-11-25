"""Stop patterns and direction (docs/DESIGN.md 15.3).

Four layers, from the cheapest up:
- `patterns.infer_direction` as a pure function on hand-made pattern data;
- the GTFS parser (`Dataset.route_patterns`) on tiny synthetic subway feeds;
- the same parser on the real subway feed, checked against facts verified by hand and against a
  slow, independent re-derivation from the raw CSV files;
- the database: the loader's `route_pattern` table and `repo.route_patterns`.

Things the spec leaves open are kept out of the assertions on purpose: whether `position` and
`pattern_no` start at 0 or 1 (only their order is checked), and what a trip that mixes N and S
platforms means (it only has to load).
"""

from __future__ import annotations

import copy
import csv
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from app import loader, repo
from app.gtfs import Dataset, load_dataset
from app.patterns import infer_direction
from app.settings import DEFAULT_GTFS_DIR

from .conftest import cleanup, new_settings
from .feeds import bus_feed, subway_feed
from .pattern_feeds import pattern_feed

Patterns = dict[tuple[str, str], list[tuple[str, ...]]]

# --------------------------------------------------------------------- infer_direction (pure)

LINE: Patterns = {
    ("A", "N"): [("s1", "s2", "s3", "s4")],
    ("A", "S"): [("s4", "s3", "s2", "s1")],
}


@pytest.mark.parametrize(
    ("from_station", "to_station", "expected"),
    [
        ("s1", "s2", "N"),  # adjacent
        ("s1", "s4", "N"),  # end to end
        ("s2", "s4", "N"),
        ("s1", "s3", "N"),  # skipping a station
        ("s2", "s1", "S"),
        ("s4", "s1", "S"),
        ("s4", "s2", "S"),
        ("s3", "s1", "S"),
    ],
)
def test_simple_line_both_ways(from_station, to_station, expected):
    assert infer_direction(LINE, "A", from_station, to_station) == expected


def test_result_is_a_plain_letter_or_none():
    assert infer_direction(LINE, "A", "s1", "s2") == "N"
    assert isinstance(infer_direction(LINE, "A", "s2", "s1"), str)
    assert infer_direction(LINE, "A", "s1", "s1") is None


def test_the_letters_come_from_the_keys_not_from_the_order_of_the_data():
    southbound_first: Patterns = {
        ("B", "S"): [("x", "y", "z")],
        ("B", "N"): [("z", "y", "x")],
    }
    assert infer_direction(southbound_first, "B", "x", "z") == "S"
    assert infer_direction(southbound_first, "B", "z", "x") == "N"


LOCAL_EXPRESS: Patterns = {
    ("A", "N"): [("s1", "s2", "s3", "s4", "s5"), ("s1", "s3", "s5")],
    ("A", "S"): [("s5", "s4", "s3", "s2", "s1"), ("s5", "s3", "s1")],
}


@pytest.mark.parametrize(
    ("from_station", "to_station", "expected"),
    [
        ("s1", "s5", "N"),  # on both patterns
        ("s1", "s3", "N"),  # on both patterns
        ("s2", "s4", "N"),  # only the local calls at both
        ("s1", "s2", "N"),  # only the local
        ("s2", "s3", "N"),
        ("s4", "s5", "N"),
        ("s5", "s1", "S"),
        ("s5", "s3", "S"),
        ("s4", "s2", "S"),  # only the local
        ("s3", "s2", "S"),
    ],
)
def test_local_and_express_patterns(from_station, to_station, expected):
    assert infer_direction(LOCAL_EXPRESS, "A", from_station, to_station) == expected


def test_a_pair_split_over_two_patterns_of_one_direction_does_not_fit():
    # s2 is only on the local, s9 only on the express: no single pattern has both.
    patterns: Patterns = {
        ("A", "N"): [("s1", "s2", "s3"), ("s1", "s9", "s3")],
        ("A", "S"): [("s3", "s2", "s1"), ("s3", "s9", "s1")],
    }
    assert infer_direction(patterns, "A", "s2", "s9") is None
    assert infer_direction(patterns, "A", "s9", "s2") is None
    assert infer_direction(patterns, "A", "s2", "s3") == "N"
    assert infer_direction(patterns, "A", "s9", "s1") == "S"


BRANCH: Patterns = {
    ("A", "N"): [("t", "u", "v", "b1"), ("t", "u", "w", "b2")],  # the line forks after u
    ("A", "S"): [("b1", "v", "u", "t"), ("b2", "w", "u", "t")],
}


@pytest.mark.parametrize(
    ("from_station", "to_station", "expected"),
    [
        ("t", "b1", "N"),  # through the first branch
        ("t", "b2", "N"),  # through the second branch
        ("u", "v", "N"),
        ("u", "w", "N"),
        ("b1", "t", "S"),
        ("b2", "u", "S"),
        ("w", "t", "S"),
        ("v", "b1", "N"),
        ("b2", "w", "S"),
        ("b1", "b2", None),  # different branches: no train goes from one to the other
        ("b2", "b1", None),
        ("v", "w", None),
        ("w", "v", None),
        ("v", "b2", None),
        ("b1", "w", None),
    ],
)
def test_branch_two_patterns_in_one_direction(from_station, to_station, expected):
    assert infer_direction(BRANCH, "A", from_station, to_station) == expected


def test_the_two_stations_must_share_a_pattern_not_just_a_direction():
    patterns: Patterns = {
        ("A", "N"): [("a", "b"), ("c", "d")],
        ("A", "S"): [("b", "a"), ("d", "c")],
    }
    assert infer_direction(patterns, "A", "b", "c") is None
    assert infer_direction(patterns, "A", "c", "b") is None
    assert infer_direction(patterns, "A", "a", "d") is None
    assert infer_direction(patterns, "A", "a", "b") == "N"
    assert infer_direction(patterns, "A", "c", "d") == "N"
    assert infer_direction(patterns, "A", "d", "c") == "S"


def test_from_after_to_is_the_opposite_direction():
    for a, b in [("s1", "s2"), ("s1", "s4"), ("s2", "s3"), ("s3", "s4")]:
        forward = infer_direction(LINE, "A", a, b)
        backward = infer_direction(LINE, "A", b, a)
        assert {forward, backward} == {"N", "S"}


@pytest.mark.parametrize("station", ["s1", "s2", "s4", "nowhere"])
def test_same_station_is_none(station):
    assert infer_direction(LINE, "A", station, station) is None


def test_same_station_is_none_even_when_a_pattern_visits_it_twice():
    loop: Patterns = {("L", "N"): [("a", "b", "c", "a")], ("L", "S"): [("a", "c", "b", "a")]}
    assert infer_direction(loop, "L", "a", "a") is None


def test_unknown_route_is_none():
    assert infer_direction(LINE, "Z", "s1", "s2") is None
    assert infer_direction(LINE, "", "s1", "s2") is None


def test_route_ids_are_matched_exactly():
    assert infer_direction(LINE, "a", "s1", "s2") is None  # not "A"
    assert infer_direction(LINE, "AX", "s1", "s2") is None
    patterns: Patterns = {**LINE, ("AX", "N"): [("s2", "s1")], ("AX", "S"): [("s1", "s2")]}
    assert infer_direction(patterns, "A", "s1", "s2") == "N"
    assert infer_direction(patterns, "AX", "s1", "s2") == "S"


def test_a_route_with_only_one_direction_known():
    patterns: Patterns = {("A", "N"): [("s1", "s2", "s3")]}
    assert infer_direction(patterns, "A", "s1", "s3") == "N"
    assert infer_direction(patterns, "A", "s3", "s1") is None  # would be S, but S has no pattern
    only_south: Patterns = {("A", "S"): [("s3", "s2", "s1")]}
    assert infer_direction(only_south, "A", "s3", "s1") == "S"
    assert infer_direction(only_south, "A", "s1", "s3") is None


@pytest.mark.parametrize(
    ("from_station", "to_station"),
    [
        ("nowhere", "s2"),  # from is not on the route
        ("s2", "nowhere"),  # to is not on the route
        ("nowhere", "elsewhere"),  # neither is
    ],
)
def test_a_station_that_is_not_on_the_route_is_none(from_station, to_station):
    assert infer_direction(LINE, "A", from_station, to_station) is None


def test_a_station_served_only_by_another_route_is_not_on_this_one():
    patterns: Patterns = {
        **LINE,
        ("B", "N"): [("s2", "x1", "x2")],
        ("B", "S"): [("x2", "x1", "s2")],
    }
    assert infer_direction(patterns, "A", "s2", "x1") is None
    assert infer_direction(patterns, "A", "x1", "s2") is None
    assert infer_direction(patterns, "B", "s2", "x1") == "N"
    assert infer_direction(patterns, "B", "x1", "s2") == "S"


def test_routes_do_not_borrow_each_others_patterns():
    # The same two stations, run in opposite senses by two routes.
    patterns: Patterns = {
        ("X", "N"): [("a", "b")],
        ("X", "S"): [("b", "a")],
        ("Y", "N"): [("b", "a")],
        ("Y", "S"): [("a", "b")],
    }
    assert infer_direction(patterns, "X", "a", "b") == "N"
    assert infer_direction(patterns, "Y", "a", "b") == "S"


def test_a_pair_that_fits_both_directions_is_none():
    # A loop: every station is met going out and coming back.
    loop: Patterns = {
        ("L", "N"): [("a", "b", "c", "d", "a")],
        ("L", "S"): [("a", "d", "c", "b", "a")],
    }
    assert infer_direction(loop, "L", "a", "b") is None  # N: a, b; S: a ... b
    assert infer_direction(loop, "L", "b", "a") is None  # N: b ... a; S: b, a
    assert infer_direction(loop, "L", "a", "c") is None
    assert infer_direction(loop, "L", "c", "a") is None


def test_a_pair_met_in_the_same_order_in_both_directions_is_none():
    odd: Patterns = {("A", "N"): [("a", "b")], ("A", "S"): [("a", "b")]}
    assert infer_direction(odd, "A", "a", "b") is None
    assert infer_direction(odd, "A", "b", "a") is None


def test_both_directions_only_fit_for_the_pair_that_is_met_twice():
    loop: Patterns = {
        ("L", "N"): [("a", "b", "c", "d", "a")],
        ("L", "S"): [("a", "d", "c", "b", "a")],
    }
    # b before c only northbound; c before b only southbound.
    assert infer_direction(loop, "L", "b", "c") == "N"
    assert infer_direction(loop, "L", "c", "b") == "S"
    assert infer_direction(loop, "L", "c", "d") == "N"
    assert infer_direction(loop, "L", "d", "c") == "S"


def test_a_shared_order_in_both_directions_is_ambiguous_but_other_pairs_are_not():
    patterns: Patterns = {
        ("A", "N"): [("a", "b", "c")],
        ("A", "S"): [("c", "a", "b")],  # a before b here too
    }
    assert infer_direction(patterns, "A", "a", "b") is None
    assert infer_direction(patterns, "A", "b", "a") is None
    assert infer_direction(patterns, "A", "b", "c") == "N"
    assert infer_direction(patterns, "A", "c", "b") == "S"


def test_one_direction_fitting_through_several_patterns_is_still_one_direction():
    patterns: Patterns = {
        ("A", "N"): [("a", "b", "c"), ("a", "c"), ("a", "b", "c", "d")],
        ("A", "S"): [("c", "b", "a")],
    }
    assert infer_direction(patterns, "A", "a", "c") == "N"


def test_a_reverse_order_in_another_pattern_of_the_same_direction_does_not_cancel():
    # "Exactly one direction fits" counts directions, not patterns.
    patterns: Patterns = {("A", "N"): [("a", "b"), ("b", "a")], ("A", "S"): [("c", "d")]}
    assert infer_direction(patterns, "A", "a", "b") == "N"
    assert infer_direction(patterns, "A", "b", "a") == "N"


def test_a_station_called_at_twice_in_one_pattern_counts_if_any_visit_is_in_order():
    # Narrow reading of "some pattern has from before to": any visit of `from` before any visit
    # of `to`. Only the "N" pattern runs b ... a, via the second a.
    patterns: Patterns = {("L", "N"): [("a", "b", "a")]}
    assert infer_direction(patterns, "L", "a", "b") == "N"
    assert infer_direction(patterns, "L", "b", "a") == "N"


def test_empty_mapping():
    assert infer_direction({}, "A", "s1", "s2") is None
    assert infer_direction({}, "A", "s1", "s1") is None


def test_a_route_with_no_patterns_in_the_mapping_values():
    patterns: Patterns = {("A", "N"): [], ("A", "S"): []}
    assert infer_direction(patterns, "A", "s1", "s2") is None


def test_one_stop_patterns_cannot_fit():
    patterns: Patterns = {("A", "N"): [("s1",)], ("A", "S"): [("s2",)]}
    assert infer_direction(patterns, "A", "s1", "s2") is None
    assert infer_direction(patterns, "A", "s2", "s1") is None


def test_infer_direction_does_not_change_its_input():
    patterns = copy.deepcopy(BRANCH)
    for a, b in [("t", "b1"), ("b1", "t"), ("b1", "b2"), ("t", "t"), ("zz", "t")]:
        infer_direction(patterns, "A", a, b)
        infer_direction(patterns, "Q", a, b)
    assert patterns == BRANCH


def test_infer_direction_gives_the_same_answer_every_time():
    answers = {infer_direction(BRANCH, "A", "t", "b2") for _ in range(5)}
    assert answers == {"N"}


# ------------------------------------------------------------------ parser: synthetic feeds


def _parse(feed: Path) -> Patterns:
    return load_dataset(feed, [], workers=1).route_patterns


def test_dataset_starts_with_no_patterns():
    assert Dataset().route_patterns == {}
    assert Dataset().route_patterns is not Dataset().route_patterns  # not shared between datasets


def test_simple_line_both_directions(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "a-n", "N", ["101", "102", "103", "104"]),
            ("A", "a-s", "S", ["104", "103", "102", "101"]),
        ],
    )
    assert _parse(feed) == {
        ("A", "N"): [("101", "102", "103", "104")],
        ("A", "S"): [("104", "103", "102", "101")],
    }


def test_keys_and_patterns_are_tuples_of_strings(tmp_path):
    feed = pattern_feed(tmp_path, [("A", "t1", "N", ["101", "102"])])
    patterns = _parse(feed)
    assert isinstance(patterns, dict)
    ((key, value),) = patterns.items()
    assert key == ("A", "N") and type(key) is tuple
    assert type(value) is list
    assert type(value[0]) is tuple
    assert all(type(s) is str for s in value[0])


def test_the_direction_is_the_suffix_of_the_platform_id(tmp_path):
    # All trips go "south" by platform id even though the trip ids and direction_id say the
    # opposite: only the suffix of the stop ids counts.
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "trip-N-looks-northbound", "S", ["101", "102"]),
            ("A", "trip-S-looks-southbound", "N", ["102", "101"]),
        ],
        direction_ids={"N": "1", "S": "0"},  # the opposite of the usual 0 = N
    )
    assert _parse(feed) == {
        ("A", "S"): [("101", "102")],
        ("A", "N"): [("102", "101")],
    }


def test_platform_ids_are_mapped_to_their_parent_stations(tmp_path):
    # The platforms' ids do not start with the parent's id, so only parent_station can map them.
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "n1", "N", ["P1", "P2", "P3"]),
            ("A", "s1", "S", ["P3", "P2", "P1"]),
        ],
        platforms={
            "P1": {"N": "x100N", "S": "x100S"},
            "P2": {"N": "y200N", "S": "y200S"},
            "P3": {"N": "z300N", "S": "z300S"},
        },
    )
    patterns = _parse(feed)
    assert patterns == {
        ("A", "N"): [("P1", "P2", "P3")],
        ("A", "S"): [("P3", "P2", "P1")],
    }
    ids = {s for ps in patterns.values() for p in ps for s in p}
    assert not {i for i in ids if i.startswith(("x", "y", "z"))}  # no platform id leaks through


def test_northbound_and_southbound_platforms_of_one_station_give_the_same_station_id(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [("A", "n", "N", ["101", "102"]), ("A", "s", "S", ["102", "101"])],
    )
    patterns = _parse(feed)
    assert set(patterns[("A", "N")][0]) == set(patterns[("A", "S")][0]) == {"101", "102"}


def test_identical_patterns_are_stored_once(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "n1", "N", ["101", "102", "103"]),
            ("A", "n2", "N", ["101", "102", "103"]),
            ("A", "n3", "N", ["101", "102", "103"]),
            ("A", "s1", "S", ["103", "102", "101"]),
            ("A", "s2", "S", ["103", "102", "101"]),
        ],
    )
    assert _parse(feed) == {
        ("A", "N"): [("101", "102", "103")],
        ("A", "S"): [("103", "102", "101")],
    }


def test_the_same_stations_in_a_different_order_are_a_different_pattern(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "t1", "N", ["101", "102", "103"]),
            ("A", "t2", "N", ["101", "103", "102"]),
        ],
    )
    assert _parse(feed)[("A", "N")] == [("101", "102", "103"), ("101", "103", "102")]


def test_a_pattern_that_is_the_start_of_a_longer_one_is_a_pattern_of_its_own(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "t1", "N", ["101", "102", "103", "104"]),
            ("A", "t2", "N", ["101", "102"]),  # a short turn
            ("A", "t3", "N", ["102", "103", "104"]),  # a trip that starts later
        ],
    )
    assert _parse(feed)[("A", "N")] == [
        ("101", "102", "103", "104"),
        ("101", "102"),
        ("102", "103", "104"),
    ]


def test_patterns_keep_the_order_in_which_they_are_first_met(tmp_path):
    express = ["101", "103", "105"]
    local = ["101", "102", "103", "104", "105"]
    other = ["101", "105"]
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "t1", "N", express),
            ("A", "t2", "N", local),
            ("A", "t3", "N", express),  # met again: keeps its first place
            ("A", "t4", "N", other),
            ("A", "t5", "N", local),
            ("A", "t6", "N", other),
        ],
    )
    assert _parse(feed)[("A", "N")] == [tuple(express), tuple(local), tuple(other)]


def test_first_met_order_is_per_direction_and_independent_of_the_other_direction(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "n1", "N", ["101", "102", "103"]),
            ("A", "s1", "S", ["103", "101"]),
            ("A", "n2", "N", ["101", "103"]),
            ("A", "s2", "S", ["103", "102", "101"]),
            ("A", "n3", "N", ["101", "102", "103"]),
        ],
    )
    patterns = _parse(feed)
    assert patterns[("A", "N")] == [("101", "102", "103"), ("101", "103")]
    assert patterns[("A", "S")] == [("103", "101"), ("103", "102", "101")]


def test_trips_of_different_routes_do_not_mix(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "a1", "N", ["101", "102", "103"]),
            ("B", "b1", "N", ["101", "103"]),  # between two A trips in the file
            ("A", "a2", "N", ["101", "102", "103"]),
            ("B", "b2", "N", ["101", "102", "103"]),  # the same stations as A, on route B
            ("C", "c1", "S", ["103", "101"]),
        ],
    )
    assert _parse(feed) == {
        ("A", "N"): [("101", "102", "103")],
        ("B", "N"): [("101", "103"), ("101", "102", "103")],
        ("C", "S"): [("103", "101")],
    }


def test_a_pattern_shared_by_two_routes_is_stored_for_each(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "a1", "N", ["101", "102"]),
            ("B", "b1", "N", ["101", "102"]),
        ],
    )
    patterns = _parse(feed)
    assert patterns[("A", "N")] == patterns[("B", "N")] == [("101", "102")]


def test_a_route_with_branches_gets_several_patterns_per_direction(tmp_path):
    trunk = ["101", "102", "103"]
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "n1", "N", [*trunk, "201", "202"]),  # branch 1
            ("A", "n2", "N", [*trunk, "301", "302", "303"]),  # branch 2
            ("A", "n3", "N", [*trunk, "201", "202"]),
            ("A", "s1", "S", ["202", "201", *reversed(trunk)]),
            ("A", "s2", "S", ["303", "302", "301", *reversed(trunk)]),
        ],
    )
    patterns = _parse(feed)
    assert patterns[("A", "N")] == [
        ("101", "102", "103", "201", "202"),
        ("101", "102", "103", "301", "302", "303"),
    ]
    assert patterns[("A", "S")] == [
        ("202", "201", "103", "102", "101"),
        ("303", "302", "301", "103", "102", "101"),
    ]


def test_local_and_express_trips_are_two_patterns(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "local", "N", ["101", "102", "103", "104", "105"]),
            ("A", "express", "N", ["101", "103", "105"]),
        ],
    )
    assert _parse(feed)[("A", "N")] == [
        ("101", "102", "103", "104", "105"),
        ("101", "103", "105"),
    ]


def test_a_station_called_at_twice_keeps_both_calls(tmp_path):
    feed = pattern_feed(tmp_path, [("L", "loop", "N", ["101", "102", "103", "101"])])
    assert _parse(feed) == {("L", "N"): [("101", "102", "103", "101")]}


def test_a_route_only_has_the_directions_it_has_trips_in(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [("A", "a1", "N", ["101", "102"]), ("B", "b1", "S", ["102", "101"])],
        extra_routes=["Z"],  # in routes.txt, no trips
    )
    patterns = _parse(feed)
    assert set(patterns) == {("A", "N"), ("B", "S")}  # no empty lists for missing directions
    assert all(patterns.values())


@pytest.mark.parametrize(("quote", "eol"), [(True, "\n"), (False, "\r\n"), (True, "\r\n")])
def test_quoted_fields_and_windows_line_endings(tmp_path, quote, eol):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "n1", "N", ["101", "102", "103"]),
            ("A", "s1", "S", ["103", "102", "101"]),
            ("A", "n2", "N", ["101", "103"]),
        ],
        quote=quote,
        eol=eol,
    )
    assert _parse(feed) == {
        ("A", "N"): [("101", "102", "103"), ("101", "103")],
        ("A", "S"): [("103", "102", "101")],
    }


def test_the_parser_gives_what_infer_direction_expects(tmp_path):
    feed = pattern_feed(
        tmp_path,
        [
            ("A", "n1", "N", ["101", "102", "103", "104"]),
            ("A", "s1", "S", ["104", "103", "102", "101"]),
        ],
    )
    patterns = _parse(feed)
    assert infer_direction(patterns, "A", "101", "103") == "N"
    assert infer_direction(patterns, "A", "103", "101") == "S"
    assert infer_direction(patterns, "A", "101", "999") is None


def test_the_smallest_existing_subway_feed_still_loads(tmp_path):
    # Its single trip calls at both platforms of one station (mixed N and S): nothing to say about
    # the direction, but loading must not fail, and only parent stations may appear.
    patterns = load_dataset(subway_feed(tmp_path), [], workers=1).route_patterns
    assert {route for route, _ in patterns} <= {"A"}
    assert {d for _, d in patterns} <= {"N", "S"}
    assert {s for ps in patterns.values() for p in ps for s in p} <= {"S1"}


def test_bus_feeds_add_no_patterns(tmp_path):
    subway = pattern_feed(tmp_path, [("A", "a1", "N", ["101", "102"])])
    bus = bus_feed(
        tmp_path,
        "bus",
        routes=[("Q1", "3")],
        trips=[("Q1", "t1", "s1")],
        stops=[("1", "ONE", 40.7, -73.9), ("2", "TWO", 40.8, -73.9)],
        times=[("t1", "1"), ("t1", "2")],
    )
    ds = load_dataset(subway, [bus], workers=1)
    assert ds.route_patterns == {("A", "N"): [("101", "102")]}


# ------------------------------------------------------------------- parser: the real feed


def _csv(path: Path) -> Iterator[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        yield from csv.DictReader(f)


def _derive_patterns_from_csv(feed_dir: Path) -> Patterns:
    """Slow, independent derivation: the rule of 15.3 applied to the raw files, no app code."""
    trip_route = {t["trip_id"]: t["route_id"] for t in _csv(feed_dir / "trips.txt")}
    parent = {
        s["stop_id"]: s["parent_station"]
        for s in _csv(feed_dir / "stops.txt")
        if s["parent_station"]
    }
    calls: dict[str, list[tuple[int, str]]] = {}  # in order of first appearance in stop_times
    for row in _csv(feed_dir / "stop_times.txt"):
        calls.setdefault(row["trip_id"], []).append((int(row["stop_sequence"]), row["stop_id"]))
    out: dict[tuple[str, str], list[tuple[str, ...]]] = defaultdict(list)
    for trip_id, rows in calls.items():
        rows.sort()
        directions = {stop[-1] for _, stop in rows}
        assert len(directions) == 1, f"trip {trip_id} mixes directions"
        pattern = tuple(parent[stop] for _, stop in rows)
        patterns = out[(trip_route[trip_id], directions.pop())]
        if pattern not in patterns:
            patterns.append(pattern)
    return dict(out)


@pytest.fixture(scope="module")
def real_dataset() -> Dataset:
    if not (DEFAULT_GTFS_DIR / "stops.txt").is_file():
        pytest.skip("gtfs_subway/ feed not present")
    return load_dataset(DEFAULT_GTFS_DIR, [], workers=1)


@pytest.fixture(scope="module")
def real_patterns(real_dataset) -> Patterns:
    return real_dataset.route_patterns


def test_real_feed_matches_an_independent_derivation(real_patterns):
    expected = _derive_patterns_from_csv(DEFAULT_GTFS_DIR)
    assert set(real_patterns) == set(expected)
    for key, patterns in expected.items():
        assert real_patterns[key] == patterns, key  # same patterns, same first-met order


def test_real_feed_every_route_runs_in_both_directions(real_dataset):
    subway = {r.id for r in real_dataset.routes.values() if r.mode == "subway"}
    assert len(subway) == 29
    assert set(real_dataset.route_patterns) == {(r, d) for r in subway for d in "NS"}


def test_real_feed_patterns_are_sane(real_dataset):
    stations = set(real_dataset.stations)
    for key, patterns in real_dataset.route_patterns.items():
        assert patterns, key
        assert len(set(patterns)) == len(patterns), f"{key} repeats a pattern"
        for p in patterns:
            assert len(p) >= 2, (key, p)
            assert set(p) <= stations, (key, set(p) - stations)  # parent stations, no platforms


def test_real_feed_the_1_train_runs_both_ways_along_the_line(real_patterns):
    # 142 South Ferry, 127 Times Sq-42 St, 101 Van Cortlandt Park-242 St.
    north, south = real_patterns[("1", "N")], real_patterns[("1", "S")]
    assert any(p[0] == "142" and p[-1] == "101" for p in north)
    assert any(p[0] == "101" and p[-1] == "142" for p in south)
    assert all(p.index("142") < p.index("127") for p in north if "142" in p and "127" in p)
    assert all(p.index("127") < p.index("142") for p in south if "142" in p and "127" in p)
    assert any("142" in p and "127" in p for p in north)
    assert any("142" in p and "127" in p for p in south)


def test_real_feed_the_7_express_is_its_own_route_with_its_own_patterns(real_patterns):
    # 726 34 St-Hudson Yards, 701 Flushing-Main St.
    assert any(p[0] == "726" and p[-1] == "701" for p in real_patterns[("7X", "N")])
    assert any(p[0] == "701" and p[-1] == "726" for p in real_patterns[("7X", "S")])
    local = max(real_patterns[("7", "N")], key=len)
    express = max(real_patterns[("7X", "N")], key=len)
    assert len(express) < len(local)
    assert set(express) <= set(local)  # the express skips stations of the local


@pytest.mark.parametrize(
    ("route", "from_station", "to_station", "expected"),
    [
        # 1: 142 South Ferry, 127 Times Sq-42 St, 101 Van Cortlandt Park-242 St.
        ("1", "142", "127", "N"),
        ("1", "127", "142", "S"),
        ("1", "142", "101", "N"),
        ("1", "101", "142", "S"),
        # L: L01 8 Av, L08 Bedford Av. The L runs "north" toward 8 Av.
        ("L", "L01", "L08", "S"),
        ("L", "L08", "L01", "N"),
        # 7: 723 Grand Central-42 St, 725 Times Sq-42 St. Westbound is S.
        ("7", "723", "725", "S"),
        ("7", "725", "723", "N"),
        # 4: 631 Grand Central-42 St, 635 14 St-Union Sq.
        ("4", "631", "635", "S"),
        ("4", "635", "631", "N"),
        # 7X: 726 34 St-Hudson Yards, 701 Flushing-Main St.
        ("7X", "726", "701", "N"),
        ("7X", "701", "726", "S"),
        # A: A02 Inwood-207 St, H04 Broad Channel, A27 42 St-Port Authority, A24 59 St.
        ("A", "A02", "H04", "S"),
        ("A", "H04", "A02", "N"),
        ("A", "A27", "A24", "N"),
        ("A", "A24", "A27", "S"),
        # GS (42 St shuttle): 901 Grand Central-42 St, 902 Times Sq-42 St.
        ("GS", "901", "902", "N"),
        ("GS", "902", "901", "S"),
    ],
)
def test_real_feed_infer_direction(real_patterns, route, from_station, to_station, expected):
    assert infer_direction(real_patterns, route, from_station, to_station) == expected


def test_real_feed_infer_direction_none_cases(real_patterns):
    assert infer_direction(real_patterns, "1", "142", "142") is None  # same station
    assert infer_direction(real_patterns, "1", "142", "R20") is None  # R20 (Union Sq, N/R/W) not 1
    assert infer_direction(real_patterns, "1", "R20", "127") is None
    assert infer_direction(real_patterns, "1", "127", "635") is None  # 635 (Union Sq) is a 4/5/6
    assert infer_direction(real_patterns, "NOPE", "142", "127") is None  # no such route
    assert infer_direction(real_patterns, "1", "nope", "127") is None  # no such station


def test_real_feed_a_branch_has_no_direction_between_its_ends(real_patterns):
    # A02 Inwood-207 St is the north end of the A. Southbound it forks: A65 Ozone Park-Lefferts
    # Blvd on one branch, H11 Far Rockaway-Mott Av on the other. Both are reached from A02, but no
    # trip goes from one branch to the other, in either direction.
    assert infer_direction(real_patterns, "A", "A02", "A65") == "S"
    assert infer_direction(real_patterns, "A", "A02", "H11") == "S"
    assert infer_direction(real_patterns, "A", "A65", "A02") == "N"
    assert infer_direction(real_patterns, "A", "H11", "A02") == "N"
    assert infer_direction(real_patterns, "A", "A65", "H11") is None
    assert infer_direction(real_patterns, "A", "H11", "A65") is None


def test_real_feed_no_pair_of_stations_fits_both_directions(real_patterns):
    # Not a rule of the spec, a fact of this feed: no route is a loop, so a pair never fits both
    # ways. A change of feed that breaks this should be looked at, not silently accepted.
    for route in {r for r, _ in real_patterns}:
        by_dir = {}
        for d in "NS":
            ordered: set[tuple[str, str]] = set()
            for p in real_patterns[(route, d)]:
                ordered |= {(a, b) for i, a in enumerate(p) for b in p[i + 1 :] if a != b}
            by_dir[d] = ordered
        assert not by_dir["N"] & by_dir["S"], route


# ------------------------------------------------------------------------------- the database


@contextmanager
def _conn(settings) -> Iterator[psycopg.Connection]:
    with psycopg.connect(
        settings.database_url,
        options=f"-c search_path={settings.db_schema}",
        row_factory=dict_row,
    ) as conn:
        yield conn


def _table_rows(conn) -> list[dict]:
    return conn.execute(
        "SELECT route_id, direction, pattern_no, position, station_id FROM route_pattern "
        "ORDER BY route_id, direction, pattern_no, position"
    ).fetchall()


def _patterns_from_table(rows: list[dict]) -> Patterns:
    """Rebuild the mapping from raw rows, ordering by pattern_no then position."""
    grouped: dict[tuple[str, str], dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:  # rows are already ordered by position within a pattern
        grouped[(r["route_id"], r["direction"])][r["pattern_no"]].append(r["station_id"])
    return {key: [tuple(p[n]) for n in sorted(p)] for key, p in grouped.items()}


def _count(conn) -> int:
    return conn.execute("SELECT count(*) AS n FROM route_pattern").fetchone()["n"]


def _cell_count(patterns: Patterns) -> int:
    return sum(len(p) for ps in patterns.values() for p in ps)


def test_loaded_table_has_the_documented_columns_and_key(loaded_settings):
    with _conn(loaded_settings) as conn:
        columns = {
            r["column_name"]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'route_pattern'"
            )
        }
        assert columns == {"route_id", "direction", "pattern_no", "position", "station_id"}
        key = [
            r["column_name"]
            for r in conn.execute(
                "SELECT kcu.column_name FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON kcu.constraint_name = tc.constraint_name "
                "AND kcu.table_schema = tc.table_schema "
                "WHERE tc.constraint_type = 'PRIMARY KEY' AND tc.table_name = 'route_pattern' "
                "AND tc.table_schema = current_schema() ORDER BY kcu.ordinal_position"
            )
        ]
        assert key == ["route_id", "direction", "pattern_no", "position"]


def test_loaded_table_refuses_a_duplicate_key(loaded_settings):
    with _conn(loaded_settings) as conn:
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO route_pattern "
                "(route_id, direction, pattern_no, position, station_id) "
                "SELECT route_id, direction, pattern_no, position, station_id FROM route_pattern "
                "LIMIT 1"
            )
        conn.rollback()


def test_loaded_row_count_matches_the_parser(loaded_settings, real_patterns):
    with _conn(loaded_settings) as conn:
        assert _count(conn) == _cell_count(real_patterns) > 0


def test_loaded_rows_are_the_parsers_patterns(loaded_settings, real_patterns):
    with _conn(loaded_settings) as conn:
        assert _patterns_from_table(_table_rows(conn)) == real_patterns


def test_loaded_rows_are_well_formed(loaded_settings):
    with _conn(loaded_settings) as conn:
        rows = _table_rows(conn)
        assert {r["direction"] for r in rows} == {"N", "S"}
        assert not conn.execute(
            "SELECT 1 FROM route_pattern p LEFT JOIN subway_station s ON s.id = p.station_id "
            "WHERE s.id IS NULL LIMIT 1"
        ).fetchone()  # every station is a known parent station
        assert not conn.execute(
            "SELECT 1 FROM route_pattern p LEFT JOIN route r ON r.id = p.route_id "
            "WHERE r.id IS NULL LIMIT 1"
        ).fetchone()
        # Within a (route, direction), pattern numbers are distinct per pattern; within a
        # pattern, positions are distinct and increase with the stop order.
        seen: dict[tuple, list[int]] = defaultdict(list)
        for r in rows:
            seen[(r["route_id"], r["direction"], r["pattern_no"])].append(r["position"])
        assert all(ps == sorted(set(ps)) for ps in seen.values())
        assert all(len(ps) >= 2 for ps in seen.values())


def test_repo_route_patterns_has_the_parsers_shape(loaded_settings, real_patterns):
    with _conn(loaded_settings) as conn:
        from_db = repo.route_patterns(conn)
    assert from_db == real_patterns  # same keys, same patterns, same order
    assert all(type(k) is tuple for k in from_db)
    assert all(type(ps) is list for ps in from_db.values())
    assert all(
        type(p) is tuple and all(type(s) is str for s in p) for ps in from_db.values() for p in ps
    )


def test_database_patterns_answer_direction_questions(loaded_settings):
    with _conn(loaded_settings) as conn:
        patterns = repo.route_patterns(conn)
    assert infer_direction(patterns, "1", "142", "127") == "N"
    assert infer_direction(patterns, "1", "127", "142") == "S"
    assert infer_direction(patterns, "L", "L01", "L08") == "S"
    assert infer_direction(patterns, "A", "A65", "H11") is None


def test_reloading_leaves_no_duplicates(base_settings, feeds_present, real_patterns):
    settings = new_settings(base_settings, "patreload")
    try:
        loader.run(settings, DEFAULT_GTFS_DIR, ())
        with _conn(settings) as conn:
            first = _count(conn)
        loader.run(settings, DEFAULT_GTFS_DIR, ())
        loader.run(settings, DEFAULT_GTFS_DIR, ())
        with _conn(settings) as conn:
            assert _count(conn) == first == _cell_count(real_patterns)
            assert repo.route_patterns(conn) == real_patterns
    finally:
        cleanup(settings)


def _branchy_feed(root: Path, name: str) -> Path:
    return pattern_feed(
        root,
        [
            ("A", "n1", "N", ["101", "102", "103", "201"]),
            ("A", "n2", "N", ["101", "102", "103", "301"]),
            ("A", "n3", "N", ["101", "103"]),
            ("A", "n4", "N", ["101", "102", "103", "201"]),
            ("A", "s1", "S", ["201", "103", "102", "101"]),
            ("B", "b1", "S", ["103", "101"]),
        ],
        name=name,
    )


_BRANCHY: Patterns = {
    ("A", "N"): [
        ("101", "102", "103", "201"),
        ("101", "102", "103", "301"),
        ("101", "103"),
    ],
    ("A", "S"): [("201", "103", "102", "101")],
    ("B", "S"): [("103", "101")],
}


def test_synthetic_feed_round_trips_through_the_database(base_settings, tmp_path):
    settings = new_settings(base_settings, "patsyn")
    try:
        loader.run(settings, _branchy_feed(tmp_path, "one"), ())
        with _conn(settings) as conn:
            rows = _table_rows(conn)
            assert len(rows) == _cell_count(_BRANCHY) == 4 + 4 + 2 + 4 + 2
            assert _patterns_from_table(rows) == _BRANCHY
            assert repo.route_patterns(conn) == _BRANCHY
            assert {(r["route_id"], r["direction"]) for r in rows} == set(_BRANCHY)
            # Each pattern of a (route, direction) has its own pattern_no.
            numbers = {
                key: {r["pattern_no"] for r in rows if (r["route_id"], r["direction"]) == key}
                for key in _BRANCHY
            }
            assert {key: len(n) for key, n in numbers.items()} == {
                key: len(ps) for key, ps in _BRANCHY.items()
            }
    finally:
        cleanup(settings)


def test_pattern_no_follows_the_order_the_patterns_were_first_met(base_settings, tmp_path):
    settings = new_settings(base_settings, "patorder")
    try:
        loader.run(settings, _branchy_feed(tmp_path, "one"), ())
        with _conn(settings) as conn:
            rows = _table_rows(conn)
            by_pattern: dict[int, tuple[str, ...]] = {}
            for r in rows:
                if (r["route_id"], r["direction"]) == ("A", "N"):
                    by_pattern.setdefault(r["pattern_no"], ())
                    by_pattern[r["pattern_no"]] += (r["station_id"],)
            assert [by_pattern[n] for n in sorted(by_pattern)] == _BRANCHY[("A", "N")]
    finally:
        cleanup(settings)


def test_reload_of_a_synthetic_feed_has_no_duplicates(base_settings, tmp_path):
    settings = new_settings(base_settings, "patdup")
    try:
        feed = _branchy_feed(tmp_path, "one")
        loader.run(settings, feed, ())
        loader.run(settings, feed, ())
        with _conn(settings) as conn:
            assert _count(conn) == _cell_count(_BRANCHY)
            assert repo.route_patterns(conn) == _BRANCHY
    finally:
        cleanup(settings)


def test_reloading_a_changed_feed_replaces_the_old_patterns(base_settings, tmp_path):
    settings = new_settings(base_settings, "patswap")
    try:
        loader.run(settings, _branchy_feed(tmp_path, "one"), ())
        replacement = pattern_feed(
            tmp_path,
            [
                ("A", "n1", "N", ["101", "103"]),  # a shorter A, one pattern
                ("A", "s1", "S", ["103", "101"]),
                ("C", "c1", "N", ["201", "301"]),  # a route that was not there
            ],
            name="two",
        )
        loader.run(settings, replacement, ())
        expected = {
            ("A", "N"): [("101", "103")],
            ("A", "S"): [("103", "101")],
            ("C", "N"): [("201", "301")],
        }
        with _conn(settings) as conn:
            assert repo.route_patterns(conn) == expected
            assert _count(conn) == _cell_count(expected)
    finally:
        cleanup(settings)


def test_repo_route_patterns_is_empty_without_rows(base_settings, tmp_path):
    settings = new_settings(base_settings, "patnone")
    try:
        feed = pattern_feed(tmp_path, [("A", "n1", "N", ["101", "102"])])
        loader.run(settings, feed, ())
        with _conn(settings) as conn:
            assert repo.route_patterns(conn) == {("A", "N"): [("101", "102")]}
            conn.execute("DELETE FROM route_pattern")
            assert repo.route_patterns(conn) == {}
    finally:
        cleanup(settings)
