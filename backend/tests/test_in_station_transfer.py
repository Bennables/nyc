"""The time to change trains inside one station is read from transfers.txt (design doc 15.8).

The feed has a row from a station to itself for most stations. It was skipped by the loader, which
left the commutes with one made-up time for every station.
"""

from __future__ import annotations

from app.gtfs import load_dataset

from .feeds import subway_feed


def test_the_time_to_change_trains_in_a_station_is_read(tmp_path):
    ds = load_dataset(subway_feed(tmp_path), [], workers=1)
    assert ds.stations["S1"].in_station_transfer_s == 180


def test_a_station_with_no_row_has_no_time(tmp_path):
    feed = subway_feed(tmp_path)
    (feed / "transfers.txt").write_text("from_stop_id,to_stop_id,transfer_type,min_transfer_time\n")
    ds = load_dataset(feed, [], workers=1)
    assert ds.stations["S1"].in_station_transfer_s is None


def test_a_row_with_no_time_is_zero(tmp_path):
    feed = subway_feed(tmp_path)
    (feed / "transfers.txt").write_text(
        "from_stop_id,to_stop_id,transfer_type,min_transfer_time\nS1,S1,2,\n"
    )
    ds = load_dataset(feed, [], workers=1)
    assert ds.stations["S1"].in_station_transfer_s == 0


def test_a_same_station_row_is_not_a_transfer_to_another_station(tmp_path):
    ds = load_dataset(subway_feed(tmp_path), [], workers=1)
    assert ds.stations["S1"].transfers == ()
