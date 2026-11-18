"""The stretch of track between two stations, so a train can be moved along it.

A route's line shapes are polylines of [lon, lat]. To go from station A to station B on a route,
both stations are projected onto the best-fitting shape and the part of the shape between them is
cut out. Distances use a flat local approximation, which is accurate to well under a metre at
the scale of a city.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

Coord = tuple[float, float]  # (lon, lat)

_M_PER_DEG_LAT = 110_574.0
_M_PER_DEG_LON_AT_EQUATOR = 111_320.0

# A shape further than this from a station is not the track that station is on.
MAX_OFFSET_M = 200.0
# Offsets within the same band of this size count as equally good, so that of two shapes that
# both pass through the stations, the shorter way wins.
_OFFSET_BAND_M = 50.0
_COORD_DECIMALS = 5  # about a metre


def distance_m(a: Coord, b: Coord) -> float:
    """The distance between two points, by the flat approximation the rest of this module uses."""
    lat0 = (a[1] + b[1]) / 2
    ax, ay = _to_m(a, lat0)
    bx, by = _to_m(b, lat0)
    return math.hypot(bx - ax, by - ay)


def _to_m(p: Coord, lat0: float) -> tuple[float, float]:
    return (
        p[0] * _M_PER_DEG_LON_AT_EQUATOR * math.cos(math.radians(lat0)),
        p[1] * _M_PER_DEG_LAT,
    )


@dataclass(frozen=True, slots=True)
class Projection:
    offset_m: float  # distance from the point to the line
    along_m: float  # distance from the start of the line to the nearest point on it
    segment: int  # index of the line segment that nearest point is on
    point: Coord  # the nearest point on the line


class Polyline:
    def __init__(self, coords: Sequence[Coord]):
        if len(coords) < 2:
            raise ValueError("a line needs at least two points")
        self.coords = [(float(x), float(y)) for x, y in coords]
        self._lat0 = sum(c[1] for c in self.coords) / len(self.coords)
        self._xy = [_to_m(c, self._lat0) for c in self.coords]
        self._cum = [0.0]
        for a, b in zip(self._xy, self._xy[1:], strict=False):
            self._cum.append(self._cum[-1] + math.dist(a, b))

    @property
    def length_m(self) -> float:
        return self._cum[-1]

    def project(self, p: Coord) -> Projection:
        px, py = _to_m(p, self._lat0)
        best: Projection | None = None
        for i in range(len(self._xy) - 1):
            ax, ay = self._xy[i]
            bx, by = self._xy[i + 1]
            dx, dy = bx - ax, by - ay
            seg_sq = dx * dx + dy * dy
            t = (
                0.0
                if seg_sq == 0
                else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_sq))
            )
            offset = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if best is None or offset < best.offset_m:
                a, b = self.coords[i], self.coords[i + 1]
                best = Projection(
                    offset_m=offset,
                    along_m=self._cum[i] + t * (self._cum[i + 1] - self._cum[i]),
                    segment=i,
                    point=(a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])),
                )
        assert best is not None
        return best

    def between(self, a: Projection, b: Projection) -> list[Coord]:
        """The line's vertices from projection `a` to projection `b`, in that order."""
        if a.along_m > b.along_m:
            return list(reversed(self.between(b, a)))
        return [a.point, *self.coords[a.segment + 1 : b.segment + 1], b.point]


def clean(points: Sequence[Coord]) -> list[Coord]:
    """Round to about a metre and drop repeats, which also makes the payload smaller."""
    out: list[Coord] = []
    for x, y in points:
        p = (round(x, _COORD_DECIMALS), round(y, _COORD_DECIMALS))
        if not out or out[-1] != p:
            out.append(p)
    return out


def path_between(
    lines: Sequence[Polyline], a: Coord, b: Coord, *, max_offset_m: float = MAX_OFFSET_M
) -> list[Coord]:
    """The route from station `a` to station `b` along the best of `lines`.

    The path starts exactly at `a` and ends exactly at `b`. When no line passes close to both,
    it is the straight line between them.
    """
    best: tuple[tuple[float, float], list[Coord]] | None = None
    for line in lines:
        pa, pb = line.project(a), line.project(b)
        worst = max(pa.offset_m, pb.offset_m)
        if worst > max_offset_m:
            continue
        key = (math.floor(worst / _OFFSET_BAND_M), abs(pa.along_m - pb.along_m))
        if best is None or key < best[0]:
            best = (key, line.between(pa, pb))
    if best is None:
        return clean([a, b])
    inside = best[1][1:-1]  # the end points are on the line, the stations are a little off it
    return clean([a, *inside, b])
