"""Small geometry helpers for shrinking GTFS shapes before they go over the wire."""

from __future__ import annotations

Coord = tuple[float, float]  # (lon, lat)


def _sq_dist_to_segment(p: Coord, a: Coord, b: Coord) -> float:
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return (p[0] - ax) ** 2 + (p[1] - ay) ** 2
    t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / (dx * dx + dy * dy)))
    return (p[0] - (ax + t * dx)) ** 2 + (p[1] - (ay + t * dy)) ** 2


def simplify(points: list[Coord], tolerance: float) -> list[Coord]:
    """Ramer-Douglas-Peucker, iterative so long shapes cannot hit the recursion limit."""
    if len(points) < 3:
        return list(points)
    tol_sq = tolerance * tolerance
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        start, end = stack.pop()
        far_idx, far_dist = -1, tol_sq
        for i in range(start + 1, end):
            d = _sq_dist_to_segment(points[i], points[start], points[end])
            if d > far_dist:
                far_idx, far_dist = i, d
        if far_idx != -1:
            keep[far_idx] = True
            stack.append((start, far_idx))
            stack.append((far_idx, end))
    return [p for p, k in zip(points, keep, strict=True) if k]


def canonical_key(points: list[Coord]) -> tuple[Coord, ...]:
    """Direction-independent identity, so a shape and its reverse collapse to one line."""
    forward = tuple(points)
    backward = tuple(reversed(points))
    return min(forward, backward)
