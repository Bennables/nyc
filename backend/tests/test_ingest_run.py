"""How `run` chooses what to poll. No Redis or Postgres needed: both are replaced."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app import ingest
from app.settings import Settings
from tests.live_helpers import bus_network, small_network


@pytest.fixture
def worker(monkeypatch):
    """`run` with its connections and feeds replaced, and a record of what it loaded."""
    seen = {"bus_network_loaded": 0, "bus_cycles": 0, "train_cycles": 0}

    def load_bus_network(_settings):
        seen["bus_network_loaded"] += 1
        return bus_network()

    def train_cycle(self, pool=None):
        seen["train_cycles"] += 1
        return []

    def bus_cycle(self):
        seen["bus_cycles"] += 1
        return []

    monkeypatch.setattr(ingest, "make_client", lambda _url: MagicMock())
    monkeypatch.setattr(ingest, "load_network", lambda _settings: small_network())
    monkeypatch.setattr(ingest, "load_bus_network", load_bus_network)
    monkeypatch.setattr(ingest.Ingestor, "cycle", train_cycle)
    monkeypatch.setattr(ingest.BusIngestor, "cycle", bus_cycle)
    return seen


def settings(**kw) -> Settings:
    return Settings(
        database_url="postgresql://x:x@localhost:1/x", redis_url="redis://localhost:1/0", **kw
    )


def test_buses_are_polled_when_there_is_a_key(worker):
    ingest.run(settings(bustime_api_key="k"), once=True)
    assert worker == {"bus_network_loaded": 1, "bus_cycles": 1, "train_cycles": 1}


def test_trains_only_skips_the_buses_even_with_a_key(worker):
    ingest.run(settings(bustime_api_key="k"), once=True, trains_only=True)
    assert worker == {"bus_network_loaded": 0, "bus_cycles": 0, "train_cycles": 1}


def test_there_are_no_buses_without_a_key(worker):
    ingest.run(settings(bustime_api_key=None), once=True)
    assert worker == {"bus_network_loaded": 0, "bus_cycles": 0, "train_cycles": 1}
