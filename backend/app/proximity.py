"""Derives walking links between nearby stops and stations from their coordinates.

Rules (chosen with the project owner):
- Only stops/stations within RADIUS_M of each other are linked, by straight-line distance.
- Links are between individual places, not clusters. A link A -> B exists only if B serves at
  least one route that A does not, so it is a genuine way to reach something new. Because that
  test is per direction, a link can exist one way and not the other.
- Subway-to-subway pairs are never derived: the MTA's own transfers.txt is authoritative there.
- Walk time is the straight-line distance inflated by DETOUR (street grid) over WALK_SPEED_MPS.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass

RADIUS_M = 150.0
DETOUR_FACTOR = 1.3
WALK_SPEED_MPS = 1.2

# Grid cells must be at least RADIUS_M wide in both axes so a 3x3 block covers every neighbour.
# 0.002 degrees is ~222 m of latitude and ~169 m of longitude at NYC's latitude.
_CELL_DEG = 0.002
_EARTH_RADIUS_M = 6_371_008.8


@dataclass(frozen=True, slots=True)
class Place:
    mode: str  # "subway" or "bus"
    id: str
    lat: float
    lon: float
    route_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class Link:
    from_mode: str
    from_id: str
    to_mode: str
    to_id: str
    distance_m: float
    walk_seconds: int


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(a))


def walk_seconds(distance_m: float) -> int:
    return round(distance_m * DETOUR_FACTOR / WALK_SPEED_MPS)


def _cell(p: Place) -> tuple[int, int]:
    return math.floor(p.lat / _CELL_DEG), math.floor(p.lon / _CELL_DEG)


def compute_links(places: list[Place], radius_m: float = RADIUS_M) -> list[Link]:
    grid: dict[tuple[int, int], list[Place]] = defaultdict(list)
    for p in places:
        grid[_cell(p)].append(p)

    links: list[Link] = []
    for a in places:
        ci, cj = _cell(a)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for b in grid.get((ci + di, cj + dj), ()):
                    if b is a or (a.mode == "subway" and b.mode == "subway"):
                        continue
                    if not (b.route_ids - a.route_ids):
                        continue
                    d = haversine_m(a.lat, a.lon, b.lat, b.lon)
                    if d <= radius_m:
                        links.append(Link(a.mode, a.id, b.mode, b.id, round(d, 1), walk_seconds(d)))
    links.sort(
        key=lambda link: (link.from_mode, link.from_id, link.distance_m, link.to_mode, link.to_id)
    )
    return links
