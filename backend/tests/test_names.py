import pytest

from app.names import pretty_stop_name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("GRAND CONCOURSE/E 161 ST", "Grand Concourse/E 161 St"),
        ("1ST AV / E 23RD ST", "1st Av / E 23rd St"),
        ("JFK AIRPORT   TERMINAL 4", "JFK Airport Terminal 4"),
        ("QUEENS BLVD/ST. JOHN'S", "Queens Blvd/St. John's"),
    ],
)
def test_pretty_stop_name(raw, expected):
    assert pretty_stop_name(raw) == expected
