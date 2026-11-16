import math

from app.geometry import canonical_key, simplify


def test_simplify_drops_collinear_points():
    pts = [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0), (3.0, 0.0)]
    assert simplify(pts, 0.01) == [(0.0, 0.0), (3.0, 0.0)]


def test_simplify_keeps_corners():
    pts = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
    assert simplify(pts, 0.01) == pts


def test_simplify_long_shape_keeps_endpoints():
    pts = [(i / 100, math.sin(i / 100)) for i in range(5000)]
    out = simplify(pts, 0.001)
    assert out[0] == pts[0] and out[-1] == pts[-1]
    assert 2 < len(out) < len(pts)


def test_canonical_key_direction_independent():
    pts = [(0.0, 0.0), (1.0, 2.0), (3.0, 1.0)]
    assert canonical_key(pts) == canonical_key(list(reversed(pts)))
