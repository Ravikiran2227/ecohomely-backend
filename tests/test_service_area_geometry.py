"""M6: point-in-polygon for pincode boundaries (synthetic shapes only)."""

import pytest

from app.service_area.geometry import GeometryError, parse_geometry
from tests.service_area_fixtures import (
    IN_HOLE_OF_A, INSIDE_A, INSIDE_B, INSIDE_B_SECOND_PIECE, ON_HOLE_EDGE_OF_A, ON_OUTER_EDGE_OF_A,
    ON_SHARED_EDGE_A_B, ON_VERTEX_OF_A, OUTSIDE_ALL, boundaries, square,
)

SHAPES = {f["properties"]["pincode"]: parse_geometry(f["geometry"]) for f in boundaries()["features"]}
A, B = SHAPES["100001"], SHAPES["100002"]


def test_inside_and_outside() -> None:
    assert A.contains(*INSIDE_A)
    assert not A.contains(*OUTSIDE_ALL)
    assert not A.contains(*INSIDE_B)


def test_boundary_points_count_as_inside() -> None:
    assert A.contains(*ON_OUTER_EDGE_OF_A)
    assert A.contains(*ON_VERTEX_OF_A)
    assert A.contains(*ON_SHARED_EDGE_A_B) and B.contains(*ON_SHARED_EDGE_A_B)


def test_holes() -> None:
    assert not A.contains(*IN_HOLE_OF_A)
    assert A.contains(*ON_HOLE_EDGE_OF_A)  # a hole's edge is the polygon's boundary


def test_multipolygon_second_piece() -> None:
    assert B.contains(*INSIDE_B_SECOND_PIECE)
    assert not B.contains(1.3, 1.3)  # between the two pieces


def test_latitude_longitude_order() -> None:
    """GeoJSON is [lng, lat]; `contains` takes (lat, lng). A non-square
    shape catches a swap."""
    tall = parse_geometry({"type": "Polygon", "coordinates": [square(10.0, 20.0, 10.5, 30.0)]})
    assert tall.contains(25.0, 10.2)       # lat 25, lng 10.2
    assert not tall.contains(10.2, 25.0)   # swapped


def test_just_outside_is_outside() -> None:
    assert not A.contains(1.05, 0.9999)
    assert not A.contains(1.1001, 1.05)


@pytest.mark.parametrize("geometry", [
    None,
    {"type": "Point", "coordinates": [1, 1]},
    {"type": "Polygon", "coordinates": []},
    {"type": "Polygon", "coordinates": [[[1, 1], [2, 1], [1, 1]]]},                    # too few positions
    {"type": "Polygon", "coordinates": [[[1, 1], [2, 1], [2, 2], [1, 2]]]},            # not closed
    {"type": "Polygon", "coordinates": [[[1, 1], [2, 2], [3, 3], [1, 1]]]},            # no area
    {"type": "Polygon", "coordinates": [[[1, 1], [200, 1], [2, 2], [1, 1]]]},          # longitude out of range
    {"type": "Polygon", "coordinates": [[[1, 1], [2, 1], [2, 95], [1, 1]]]},           # latitude out of range
    {"type": "Polygon", "coordinates": [[[1, 1], [2, 1], ["2", 2], [1, 1]]]},          # not a number
    {"type": "Polygon", "coordinates": [[[1, 1], [2, 1], [True, 2], [1, 1]]]},         # bool is not a number
    {"type": "Polygon", "coordinates": [[[1, 1], [2, 1], [float("nan"), 2], [1, 1]]]},  # not finite
    {"type": "MultiPolygon", "coordinates": []},
])
def test_invalid_geometry_is_rejected(geometry: object) -> None:
    with pytest.raises(GeometryError):
        parse_geometry(geometry)
