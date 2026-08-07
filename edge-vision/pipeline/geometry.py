"""Polygons and line segments, in frame pixels.

Small enough to read in one sitting, which is the point: zone membership and
line crossing decide whether a customer's phone buzzes at 2 a.m., and a bug in
either is a bug nobody can debug from the outside.
"""

from __future__ import annotations

from typing import Iterable, List, Sequence, Tuple

__all__ = [
    "Point",
    "Polygon",
    "Segment",
    "point_in_polygon",
    "segment_side",
    "segments_intersect",
]

Point = Tuple[float, float]


def point_in_polygon(point: Point, polygon: Sequence[Point]) -> bool:
    """Ray-casting, with points exactly on an edge counted as inside.

    On-edge matters more than it sounds. Zones are drawn by dragging on a
    snapshot, so vertices land on round numbers and a subject walking down a
    boundary produces foot points that hit the edge exactly. Excluding them
    makes a rule flicker on and off once a second, which is one push
    notification per second.
    """
    if len(polygon) < 3:
        raise ValueError("a polygon needs at least three vertices")
    x, y = point
    n = len(polygon)
    inside = False
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if _on_segment((x, y), (x1, y1), (x2, y2)):
            return True
        # Half-open rule on y avoids double-counting a vertex.
        if (y1 > y) != (y2 > y):
            x_at_y = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < x_at_y:
                inside = not inside
    return inside


def _on_segment(p: Point, a: Point, b: Point, eps: float = 1e-9) -> bool:
    cross = (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
    if abs(cross) > eps * max(1.0, abs(b[0] - a[0]) + abs(b[1] - a[1])):
        return False
    return (
        min(a[0], b[0]) - eps <= p[0] <= max(a[0], b[0]) + eps
        and min(a[1], b[1]) - eps <= p[1] <= max(a[1], b[1]) + eps
    )


def segment_side(point: Point, a: Point, b: Point) -> int:
    """Which side of the directed line a->b the point is on.

    +1 left, -1 right, 0 on the line. "Left" and "right" are in image
    coordinates (y down), so a line drawn left-to-right across a gate has
    "above" on its right. The config calls the two sides ``forward`` and
    ``reverse`` rather than naming compass directions, precisely because that
    is confusing.
    """
    cross = (b[0] - a[0]) * (point[1] - a[1]) - (b[1] - a[1]) * (point[0] - a[0])
    if cross > 1e-9:
        return 1
    if cross < -1e-9:
        return -1
    return 0


class Polygon:
    """A named closed polygon with a cached bounding box."""

    __slots__ = ("name", "points", "_minx", "_miny", "_maxx", "_maxy")

    def __init__(self, name: str, points: Iterable[Point]):
        pts: List[Point] = [(float(x), float(y)) for x, y in points]
        if len(pts) < 3:
            raise ValueError(
                f"zone {name!r} has {len(pts)} vertices; a zone needs at least 3"
            )
        self.name = name
        self.points = pts
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        self._minx, self._maxx = min(xs), max(xs)
        self._miny, self._maxy = min(ys), max(ys)

    def contains(self, point: Point) -> bool:
        x, y = point
        if x < self._minx or x > self._maxx or y < self._miny or y > self._maxy:
            return False
        return point_in_polygon(point, self.points)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Polygon({self.name!r}, {len(self.points)} vertices)"


class Segment:
    """A directed line segment: the thing a subject crosses."""

    __slots__ = ("name", "a", "b")

    def __init__(self, name: str, a: Point, b: Point):
        if a == b:
            raise ValueError(f"line {name!r} has zero length")
        self.name = name
        self.a = (float(a[0]), float(a[1]))
        self.b = (float(b[0]), float(b[1]))

    def side(self, point: Point) -> int:
        return segment_side(point, self.a, self.b)

    def crossed(self, previous: Point, current: Point) -> int:
        """Did the step previous->current cross this line, and which way?

        Returns +1 for a reverse->forward crossing, -1 for forward->reverse,
        0 for no crossing. Requires the *segment* to be crossed, not the
        infinite line: a person walking past the far end of a driveway line is
        not entering the driveway.

        A step that starts or ends exactly *on* the line reports 0. That is
        why `LineRule` does not use this method for its own bookkeeping -- it
        remembers the last point that was definitively on one side, so a
        subject who steps on the line and then off it is still counted. This
        method is the stateless geometric primitive, and the difference
        between the two is a crossing that would otherwise be lost.
        """
        s1 = self.side(previous)
        s2 = self.side(current)
        if s1 == s2 or s1 == 0 or s2 == 0:
            # A step that starts or ends exactly on the line is deferred rather
            # than counted. The next step resolves it, and one frame of latency
            # is cheaper than a double count.
            return 0
        if not segments_intersect(previous, current, self.a, self.b):
            return 0
        return 1 if s2 > 0 else -1


def segments_intersect(p1: Point, p2: Point, q1: Point, q2: Point) -> bool:
    d1 = segment_side(p1, q1, q2)
    d2 = segment_side(p2, q1, q2)
    d3 = segment_side(q1, p1, p2)
    d4 = segment_side(q2, p1, p2)
    return d1 != d2 and d3 != d4
