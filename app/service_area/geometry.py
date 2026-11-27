"""Point-in-polygon for pincode boundaries (M6). Plain Python, no new
dependency.

Coordinates are WGS84 degrees. GeoJSON positions are [longitude, latitude]
(longitude FIRST); `Area.contains` takes (latitude, longitude) like the
booking, so the order is converted in exactly one place (`parse_geometry`).

Edge rule: a point ON an area's boundary (outer edge, vertex, or the edge
of a hole) counts as inside. Two enabled pincodes sharing an edge both
contain a point on it; `check.py` resolves that deterministically."""

import math
from dataclasses import dataclass
from typing import Any

# Degrees. Far below GPS precision (1e-9 deg is ~0.1 mm) and far above
# floating-point error for coordinates of this size.
_EDGE_TOLERANCE = 1e-9


class GeometryError(ValueError):
    """An invalid boundary shape (configuration error)."""


@dataclass(frozen=True)
class Ring:
    """A closed ring of (x=longitude, y=latitude) points; first == last."""

    points: tuple[tuple[float, float], ...]

    def locate(self, x: float, y: float) -> str:
        """'on' (boundary), 'in' or 'out'."""
        pts = self.points
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            if _on_segment(x, y, ax, ay, bx, by):
                return "on"
        inside = False
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            if (ay > y) != (by > y):
                crossing = ax + (y - ay) * (bx - ax) / (by - ay)
                if x < crossing:
                    inside = not inside
        return "in" if inside else "out"


@dataclass(frozen=True)
class Polygon:
    outer: Ring
    holes: tuple[Ring, ...]

    def contains(self, x: float, y: float) -> bool:
        if self.outer.locate(x, y) == "out":
            return False
        # Strictly inside a hole is outside the polygon; a hole's edge is the
        # polygon's boundary, so it stays inside (edge rule).
        return not any(hole.locate(x, y) == "in" for hole in self.holes)


@dataclass(frozen=True)
class Area:
    """One pincode's boundary: one or more polygons (GeoJSON Polygon or
    MultiPolygon)."""

    polygons: tuple[Polygon, ...]
    min_lng: float
    min_lat: float
    max_lng: float
    max_lat: float

    def contains(self, latitude: float, longitude: float) -> bool:
        x, y = longitude, latitude
        t = _EDGE_TOLERANCE
        if not (self.min_lng - t <= x <= self.max_lng + t and self.min_lat - t <= y <= self.max_lat + t):
            return False
        return any(polygon.contains(x, y) for polygon in self.polygons)


def _on_segment(x: float, y: float, ax: float, ay: float, bx: float, by: float) -> bool:
    t = _EDGE_TOLERANCE
    if not (min(ax, bx) - t <= x <= max(ax, bx) + t and min(ay, by) - t <= y <= max(ay, by) + t):
        return False
    length = math.hypot(bx - ax, by - ay)
    if length == 0:
        return math.hypot(x - ax, y - ay) <= t
    # Distance from the point to the segment's line.
    return abs((bx - ax) * (y - ay) - (by - ay) * (x - ax)) / length <= t


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise GeometryError("a coordinate is not a finite number")
    return float(value)


def _ring(raw: Any) -> Ring:
    if not isinstance(raw, list) or len(raw) < 4:
        raise GeometryError("a ring needs at least 4 positions")
    points: list[tuple[float, float]] = []
    for position in raw:
        if not isinstance(position, list) or len(position) not in (2, 3):
            raise GeometryError("a position must be [longitude, latitude]")
        lng, lat = _number(position[0]), _number(position[1])
        if not (-180 <= lng <= 180 and -90 <= lat <= 90):
            raise GeometryError("a position is outside longitude -180..180 / latitude -90..90")
        points.append((lng, lat))
    if points[0] != points[-1]:
        raise GeometryError("a ring is not closed (first position must equal the last)")
    if len(set(points)) < 3:
        raise GeometryError("a ring needs at least 3 distinct positions")
    # Shoelace: a ring enclosing no area cannot contain anything.
    doubled_area = sum(ax * by - bx * ay for (ax, ay), (bx, by) in zip(points, points[1:]))
    if abs(doubled_area) <= 1e-14:
        raise GeometryError("a ring encloses no area")
    return Ring(tuple(points))


def _polygon(raw: Any) -> Polygon:
    if not isinstance(raw, list) or not raw:
        raise GeometryError("a polygon needs an outer ring")
    rings = [_ring(r) for r in raw]
    return Polygon(outer=rings[0], holes=tuple(rings[1:]))


def parse_geometry(raw: Any) -> Area:
    """A GeoJSON Polygon or MultiPolygon geometry -> Area."""
    if not isinstance(raw, dict):
        raise GeometryError("a geometry must be an object")
    kind, coordinates = raw.get("type"), raw.get("coordinates")
    if kind == "Polygon":
        polygons = [_polygon(coordinates)]
    elif kind == "MultiPolygon":
        if not isinstance(coordinates, list) or not coordinates:
            raise GeometryError("a MultiPolygon needs at least one polygon")
        polygons = [_polygon(p) for p in coordinates]
    else:
        raise GeometryError("a geometry must be a Polygon or MultiPolygon")
    xs = [x for p in polygons for x, _ in p.outer.points]
    ys = [y for p in polygons for _, y in p.outer.points]
    return Area(polygons=tuple(polygons), min_lng=min(xs), min_lat=min(ys), max_lng=max(xs), max_lat=max(ys))
