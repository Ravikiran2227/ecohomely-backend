"""The Owner-approved service-area configuration (M6): load and validate.

Two files, both reviewed in the repository (`docs/service_area_pincodes.md`):

  <config>.json            the pincode list: Owner approval, boundary
                           source/licence/hash, and per pincode its
                           territory code, enabled flag and Ops evidence
  <boundaries>.geojson     the boundary shape of each listed pincode, from
                           a documented dataset (never synthetic)

Everything is checked here, once, at startup; any problem is a
`ServiceAreaConfigError` and the API refuses to start. Nothing is ever
assumed: an unknown key, a missing field or a hash mismatch is an error,
and with enforcement on at least one pincode must be enabled.

Only the files are checked here. Whether each territory exists and is
active is a database fact, checked on every booking (`check.py`) and by
the read-only Ops report (`verify.py`)."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from app.service_area.geometry import Area, GeometryError, parse_geometry

SCHEMA_VERSION = 1
PINCODE = re.compile(r"[1-9][0-9]{5}")
SHA256 = re.compile(r"[0-9a-f]{64}")
_TOP_KEYS = {"schema_version", "city", "approved_by", "approved_on", "boundaries", "pincodes"}
_BOUNDARY_KEYS = {"file", "sha256", "source", "licence"}
_ENTRY_REQUIRED = {"pincode", "territory_code", "enabled"}
_ENTRY_KEYS = _ENTRY_REQUIRED | {"verified_by", "verified_on", "evidence_ref", "notes"}


class ServiceAreaConfigError(ValueError):
    """The service-area configuration is missing or invalid."""


@dataclass(frozen=True)
class PincodeEntry:
    pincode: str
    territory_code: str
    enabled: bool
    verified_by: str
    verified_on: date | None
    evidence_ref: str
    notes: str


@dataclass(frozen=True)
class ServiceAreaConfig:
    city: str
    approved_by: str
    approved_on: date
    boundary_source: str
    boundary_licence: str
    config_sha256: str
    boundary_sha256: str
    entries: tuple[PincodeEntry, ...]
    # Boundary of every pincode that has one in the boundary file.
    areas: dict[str, Area] = field(repr=False)

    @property
    def enabled(self) -> tuple[PincodeEntry, ...]:
        return tuple(e for e in self.entries if e.enabled)


def _text(container: dict[str, Any], key: str, where: str, *, required: bool = True) -> str:
    value = container.get(key, "")
    if not isinstance(value, str):
        raise ServiceAreaConfigError(f"{where}: '{key}' must be a string")
    value = value.strip()
    if required and not value:
        raise ServiceAreaConfigError(f"{where}: '{key}' is required")
    return value


def _date(container: dict[str, Any], key: str, where: str, *, required: bool = True) -> date | None:
    value = _text(container, key, where, required=required)
    if not value:
        return None
    message = f"{where}: '{key}' must be a date YYYY-MM-DD"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ServiceAreaConfigError(message)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ServiceAreaConfigError(message) from None


def _object(raw: Any, where: str, allowed: set[str], required: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ServiceAreaConfigError(f"{where} must be a JSON object")
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ServiceAreaConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")
    missing = sorted(required - set(raw))
    if missing:
        raise ServiceAreaConfigError(f"{where}: missing key(s) {', '.join(missing)}")
    return raw


def _read_json(path: Path, what: str) -> tuple[Any, str]:
    try:
        data = path.read_bytes()
    except OSError:
        raise ServiceAreaConfigError(f"{what} cannot be read: {path}") from None
    try:
        return json.loads(data.decode("utf-8")), hashlib.sha256(data).hexdigest()
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ServiceAreaConfigError(f"{what} is not valid UTF-8 JSON: {path}") from None


def _entry(raw: Any, index: int) -> PincodeEntry:
    where = f"pincodes[{index}]"
    raw = _object(raw, where, _ENTRY_KEYS, _ENTRY_REQUIRED)
    pincode = raw["pincode"]
    if not isinstance(pincode, str) or not PINCODE.fullmatch(pincode):
        raise ServiceAreaConfigError(f"{where}: 'pincode' must be 6 digits as a string, not starting with 0")
    where = f"pincode {pincode}"
    if not isinstance(raw["enabled"], bool):
        raise ServiceAreaConfigError(f"{where}: 'enabled' must be true or false")
    enabled = raw["enabled"]
    # An enabled pincode needs its territory and the Ops evidence; a
    # disabled one may still be waiting for them.
    entry = PincodeEntry(
        pincode=pincode,
        territory_code=_text(raw, "territory_code", where, required=enabled),
        enabled=enabled,
        verified_by=_text(raw, "verified_by", where, required=enabled),
        verified_on=_date(raw, "verified_on", where, required=enabled),
        evidence_ref=_text(raw, "evidence_ref", where, required=enabled),
        notes=_text(raw, "notes", where, required=False),
    )
    if len(entry.territory_code) > 32:
        raise ServiceAreaConfigError(f"{where}: 'territory_code' is longer than a territory code (32)")
    return entry


def _boundary_path(config_path: Path, relative: str) -> Path:
    """The boundary file, relative to the config file's folder and inside it."""
    pure = PurePosixPath(relative)
    if pure.is_absolute() or ".." in pure.parts or "\\" in relative or ":" in relative:
        raise ServiceAreaConfigError("boundaries.file must be a relative path inside the config folder")
    return config_path.parent.joinpath(*pure.parts)


def _areas(raw: Any, listed: set[str]) -> dict[str, Area]:
    if not isinstance(raw, dict) or raw.get("type") != "FeatureCollection" or not isinstance(
            raw.get("features"), list):
        raise ServiceAreaConfigError("the boundary file must be a GeoJSON FeatureCollection")
    areas: dict[str, Area] = {}
    for index, feature in enumerate(raw["features"]):
        where = f"boundary feature {index}"
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ServiceAreaConfigError(f"{where} is not a GeoJSON Feature")
        properties = feature.get("properties")
        pincode = properties.get("pincode") if isinstance(properties, dict) else None
        if not isinstance(pincode, str) or not PINCODE.fullmatch(pincode):
            raise ServiceAreaConfigError(f"{where}: properties.pincode must be a 6-digit string")
        if pincode not in listed:
            raise ServiceAreaConfigError(f"{where}: pincode {pincode} is not in the pincode list")
        if pincode in areas:
            raise ServiceAreaConfigError(f"{where}: pincode {pincode} has more than one boundary feature")
        try:
            areas[pincode] = parse_geometry(feature.get("geometry"))
        except GeometryError as exc:
            raise ServiceAreaConfigError(f"boundary of pincode {pincode}: {exc}") from None
    return areas


def is_synthetic(source: str, licence: str) -> bool:
    """A boundary file that says it is synthetic (the local profile and the tests label theirs so)."""
    return "SYNTHETIC" in f"{source} {licence}".upper()


def load_service_area(path: str | Path | None, *, require_enabled: bool = True,
                      production: bool = False) -> ServiceAreaConfig:
    """Loads and validates both files. `require_enabled` (startup with
    enforcement on): at least one pincode must be enabled. The read-only
    Ops report loads with it off, to check pincodes before enabling them."""
    if path is None or not str(path).strip():
        raise ServiceAreaConfigError("SERVICE_AREA_CONFIG_PATH is not set")
    config_path = Path(path)
    raw, config_sha = _read_json(config_path, "The service-area config")
    raw = _object(raw, "The service-area config", _TOP_KEYS, _TOP_KEYS)
    if raw["schema_version"] != SCHEMA_VERSION or isinstance(raw["schema_version"], bool):
        raise ServiceAreaConfigError(f"schema_version must be {SCHEMA_VERSION}")
    city = _text(raw, "city", "config")
    approved_by = _text(raw, "approved_by", "config")
    approved_on = _date(raw, "approved_on", "config")
    assert approved_on is not None
    boundaries = _object(raw["boundaries"], "boundaries", _BOUNDARY_KEYS, _BOUNDARY_KEYS)
    source = _text(boundaries, "source", "boundaries")
    licence = _text(boundaries, "licence", "boundaries")
    expected_sha = _text(boundaries, "sha256", "boundaries").lower()
    if not SHA256.fullmatch(expected_sha):
        raise ServiceAreaConfigError("boundaries.sha256 must be a SHA-256 hex digest")

    if not isinstance(raw["pincodes"], list):
        raise ServiceAreaConfigError("'pincodes' must be a list")
    entries = tuple(_entry(item, i) for i, item in enumerate(raw["pincodes"]))
    seen: set[str] = set()
    for entry in entries:
        if entry.pincode in seen:
            raise ServiceAreaConfigError(f"pincode {entry.pincode} is listed more than once")
        seen.add(entry.pincode)

    boundary_raw, boundary_sha = _read_json(
        _boundary_path(config_path, _text(boundaries, "file", "boundaries")), "The boundary file")
    if boundary_sha != expected_sha:
        raise ServiceAreaConfigError("the boundary file's SHA-256 does not match boundaries.sha256")
    areas = _areas(boundary_raw, seen)
    for entry in entries:
        if entry.enabled and entry.pincode not in areas:
            raise ServiceAreaConfigError(f"pincode {entry.pincode} is enabled but has no boundary")

    if production and is_synthetic(source, licence):
        raise ServiceAreaConfigError("the boundary file is labelled SYNTHETIC test data, which is refused when "
                                     "APP_ENV=production (real boundaries from a documented dataset are required)")
    config = ServiceAreaConfig(city=city, approved_by=approved_by, approved_on=approved_on,
                               boundary_source=source, boundary_licence=licence, config_sha256=config_sha,
                               boundary_sha256=boundary_sha, entries=entries, areas=areas)
    if require_enabled and not config.enabled:
        raise ServiceAreaConfigError("no pincode is enabled")
    return config
