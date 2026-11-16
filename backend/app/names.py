"""Presentation helpers for GTFS text fields."""

from __future__ import annotations

import re

# Words that should stay upper-case when title-casing the MTA's ALL CAPS bus stop names.
_ACRONYMS = frozenset(
    {
        "JFK",
        "LGA",
        "LIC",
        "BQE",
        "NYC",
        "NY",
        "CUNY",
        "SUNY",
        "HS",
        "PS",
        "MS",
        "IS",
        "FDR",
        "LIRR",
        "US",
    }
)
_WORD = re.compile(r"[A-Za-z0-9']+")


def _fix_word(m: re.Match[str]) -> str:
    w = m.group()
    if w.upper() in _ACRONYMS:
        return w.upper()
    if w[0].isdigit():  # ordinals such as 1ST, 22ND
        return w.lower()
    return w.capitalize()


def pretty_stop_name(name: str) -> str:
    """'GRAND CONCOURSE/E 161 ST' -> 'Grand Concourse/E 161 St'."""
    return _WORD.sub(_fix_word, " ".join(name.split()))
