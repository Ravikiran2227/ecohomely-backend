"""M6 SYNTHETIC TEST DATA — NOT A REAL SERVICE AREA.

Every pincode, territory code and boundary here is invented for tests:
the squares lie in the open Atlantic Ocean near latitude 1, longitude 1
(nowhere near India), the pincodes are format-valid placeholders that
mean nothing, and the territory codes start with TEST-. Never copy any of
it into a real configuration; real boundaries come only from a documented
dataset (docs/service_area_pincodes.md)."""

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

LABEL = "SYNTHETIC TEST DATA - NOT A REAL SERVICE AREA"

# Enabled, territory TEST-SA-A. Square lng 1.0-1.1, lat 1.0-1.1, with a hole
# lng 1.04-1.06, lat 1.04-1.06.
PIN_A = "100001"
# Enabled, territory TEST-SA-B. Square lng 1.1-1.2, lat 1.0-1.1 (shares A's
# east edge), plus a second piece lng 1.5-1.6, lat 1.5-1.6.
PIN_B = "100002"
# Listed but DISABLED (no evidence yet). Square lng 1.3-1.4, lat 1.0-1.1.
PIN_OFF = "100003"
TERRITORY_A = "TEST-SA-A"
TERRITORY_B = "TEST-SA-B"

# (latitude, longitude) as the booking sends them.
INSIDE_A = (1.02, 1.02)
INSIDE_B = (1.05, 1.15)
INSIDE_B_SECOND_PIECE = (1.55, 1.55)
IN_HOLE_OF_A = (1.05, 1.05)
ON_HOLE_EDGE_OF_A = (1.05, 1.04)
ON_OUTER_EDGE_OF_A = (1.05, 1.0)
ON_VERTEX_OF_A = (1.0, 1.0)
ON_SHARED_EDGE_A_B = (1.05, 1.1)
INSIDE_DISABLED = (1.05, 1.35)
OUTSIDE_ALL = (1.8, 1.8)


def square(min_lng: float, min_lat: float, max_lng: float, max_lat: float) -> list[list[float]]:
    return [[min_lng, min_lat], [max_lng, min_lat], [max_lng, max_lat], [min_lng, max_lat], [min_lng, min_lat]]


def feature(pincode: str, geometry: dict[str, Any]) -> dict[str, Any]:
    return {"type": "Feature", "properties": {"pincode": pincode, "label": LABEL}, "geometry": geometry}


def boundaries() -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": [
        feature(PIN_A, {"type": "Polygon", "coordinates": [square(1.0, 1.0, 1.1, 1.1),
                                                           square(1.04, 1.04, 1.06, 1.06)]}),
        feature(PIN_B, {"type": "MultiPolygon", "coordinates": [[square(1.1, 1.0, 1.2, 1.1)],
                                                                [square(1.5, 1.5, 1.6, 1.6)]]}),
        feature(PIN_OFF, {"type": "Polygon", "coordinates": [square(1.3, 1.0, 1.4, 1.1)]}),
    ]}


def entry(pincode: str, territory_code: str, enabled: bool = True) -> dict[str, Any]:
    return {"pincode": pincode, "territory_code": territory_code, "enabled": enabled,
            "verified_by": "TEST Ops" if enabled else "", "verified_on": "2030-01-01" if enabled else "",
            "evidence_ref": "TEST-EVIDENCE" if enabled else "", "notes": LABEL}


def config(boundary_sha256: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "city": "TEST CITY (synthetic)",
        "approved_by": "TEST Owner",
        "approved_on": "2030-01-01",
        "boundaries": {"file": "boundaries/test.geojson", "sha256": boundary_sha256,
                       "source": LABEL, "licence": "test data, no licence"},
        "pincodes": [entry(PIN_A, TERRITORY_A), entry(PIN_B, TERRITORY_B), entry(PIN_OFF, "", enabled=False)],
    }


def write_config(folder: Path, *, edit_config: Callable[[dict[str, Any]], None] | None = None,
                 edit_boundaries: Callable[[dict[str, Any]], None] | None = None,
                 boundary_bytes: bytes | None = None, config_bytes: bytes | None = None) -> Path:
    """Writes the synthetic config + boundary file (with a matching hash
    unless an edit changes it) and returns the config path."""
    (folder / "boundaries").mkdir(parents=True, exist_ok=True)
    shapes = boundaries()
    if edit_boundaries is not None:
        edit_boundaries(shapes)
    data = boundary_bytes if boundary_bytes is not None else json.dumps(shapes).encode()
    (folder / "boundaries" / "test.geojson").write_bytes(data)
    document = config(hashlib.sha256(data).hexdigest())
    if edit_config is not None:
        edit_config(document)
    path = folder / "service_area.json"
    path.write_bytes(config_bytes if config_bytes is not None else json.dumps(document).encode())
    return path


def disable(pincode: str) -> Callable[[dict[str, Any]], None]:
    def edit(document: dict[str, Any]) -> None:
        for item in document["pincodes"]:
            if item["pincode"] == pincode:
                item["enabled"] = False
    return edit


