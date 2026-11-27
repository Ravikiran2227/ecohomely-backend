"""M6: service-area configuration — loading, validation and startup.

Off (default): never read. On: any configuration problem refuses startup
(never accept-all). Synthetic test data only (`service_area_fixtures`)."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.main import create_app
from app.service_area.config import ServiceAreaConfigError, load_service_area
from tests.conftest import StubDatabase, make_settings
from tests.production_auth import create_production_app
from tests.service_area_fixtures import PIN_A, PIN_B, PIN_OFF, disable, entry, write_config


def test_valid_config_loads(tmp_path: Path) -> None:
    config = load_service_area(write_config(tmp_path))
    assert [e.pincode for e in config.enabled] == [PIN_A, PIN_B]
    assert {e.pincode for e in config.entries} == {PIN_A, PIN_B, PIN_OFF}
    assert set(config.areas) == {PIN_A, PIN_B, PIN_OFF}
    assert len(config.config_sha256) == len(config.boundary_sha256) == 64


def test_disabled_pincode_needs_no_boundary_or_evidence(tmp_path: Path) -> None:
    def drop_off_boundary(shapes: dict[str, Any]) -> None:
        shapes["features"] = [f for f in shapes["features"] if f["properties"]["pincode"] != PIN_OFF]

    config = load_service_area(write_config(tmp_path, edit_boundaries=drop_off_boundary))
    assert PIN_OFF not in config.areas


def test_no_enabled_pincode_is_an_error_at_startup_but_not_for_the_ops_report(tmp_path: Path) -> None:
    def none_enabled(document: dict[str, Any]) -> None:
        disable(PIN_A)(document)
        disable(PIN_B)(document)

    path = write_config(tmp_path, edit_config=none_enabled)
    with pytest.raises(ServiceAreaConfigError, match="no pincode is enabled"):
        load_service_area(path)
    assert load_service_area(path, require_enabled=False).enabled == ()


def _set(key: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def edit(document: dict[str, Any]) -> None:
        document[key] = value
    return edit


def _delete(key: str) -> Callable[[dict[str, Any]], None]:
    def edit(document: dict[str, Any]) -> None:
        del document[key]
    return edit


def _boundary(key: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def edit(document: dict[str, Any]) -> None:
        document["boundaries"][key] = value
    return edit


def _pin(index: int, **changes: Any) -> Callable[[dict[str, Any]], None]:
    def edit(document: dict[str, Any]) -> None:
        for key, value in changes.items():
            if value is _DELETE:
                del document["pincodes"][index][key]
            else:
                document["pincodes"][index][key] = value
    return edit


_DELETE = object()


@pytest.mark.parametrize(("edit", "message"), [
    (_set("schema_version", 2), "schema_version"),
    (_set("schema_version", True), "schema_version"),
    (_set("unexpected", 1), "unknown key"),
    (_delete("approved_by"), "missing key"),
    (_set("approved_by", " "), "approved_by"),
    (_set("approved_on", "01-01-2030"), "approved_on"),
    (_set("approved_on", "2030-02-30"), "approved_on"),
    (_set("city", ""), "city"),
    (_set("pincodes", {}), "list"),
    (_boundary("source", ""), "source"),
    (_boundary("licence", ""), "licence"),
    (_boundary("sha256", "abc"), "SHA-256 hex"),
    (_boundary("sha256", "0" * 64), "does not match"),
    (_boundary("file", "../outside.geojson"), "inside the config folder"),
    (_boundary("file", "/etc/test.geojson"), "inside the config folder"),
    (_boundary("file", "C:/test.geojson"), "inside the config folder"),
    (_boundary("file", "boundaries/missing.geojson"), "cannot be read"),
    (_pin(0, pincode="10001"), "6 digits"),
    (_pin(0, pincode="1000011"), "6 digits"),
    (_pin(0, pincode="000001"), "6 digits"),
    (_pin(0, pincode=100001), "6 digits"),
    (_pin(0, pincode="10000a"), "6 digits"),
    (_pin(1, pincode=PIN_A), "more than once"),
    (_pin(0, enabled="yes"), "true or false"),
    (_pin(0, territory_code=""), "territory_code"),
    (_pin(0, verified_by=""), "verified_by"),
    (_pin(0, verified_on=""), "verified_on"),
    (_pin(0, verified_on="yesterday"), "verified_on"),
    (_pin(0, evidence_ref=""), "evidence_ref"),
    (_pin(0, territory_code="X" * 33), "32"),
    (_pin(0, extra="x"), "unknown key"),
    (_pin(0, enabled=_DELETE), "missing key"),
])
def test_invalid_config_is_rejected(tmp_path: Path, edit: Callable[[dict[str, Any]], None], message: str) -> None:
    with pytest.raises(ServiceAreaConfigError, match=message):
        load_service_area(write_config(tmp_path, edit_config=edit))


def _features(edit: Callable[[list[dict[str, Any]]], None]) -> Callable[[dict[str, Any]], None]:
    def apply(shapes: dict[str, Any]) -> None:
        edit(shapes["features"])
    return apply


@pytest.mark.parametrize(("edit", "message"), [
    (lambda s: s.update(type="Feature"), "FeatureCollection"),
    (_features(lambda f: f.append(f[0])), "more than one boundary"),
    (_features(lambda f: f[0]["properties"].update(pincode="999999")), "not in the pincode list"),
    (_features(lambda f: f[0]["properties"].pop("pincode")), "properties.pincode"),
    (_features(lambda f: f[0].update(type="Thing")), "not a GeoJSON Feature"),
    (_features(lambda f: f[0].update(geometry={"type": "Point", "coordinates": [1, 1]})), "Polygon"),
    (_features(lambda f: f.pop(0)), f"pincode {PIN_A} is enabled but has no boundary"),
])
def test_invalid_boundaries_are_rejected(tmp_path: Path, edit: Callable[[dict[str, Any]], None],
                                         message: str) -> None:
    with pytest.raises(ServiceAreaConfigError, match=message):
        load_service_area(write_config(tmp_path, edit_boundaries=edit))


def test_missing_or_unreadable_files(tmp_path: Path) -> None:
    for path in (None, "", "  "):
        with pytest.raises(ServiceAreaConfigError, match="not set"):
            load_service_area(path)
    with pytest.raises(ServiceAreaConfigError, match="cannot be read"):
        load_service_area(tmp_path / "absent.json")
    with pytest.raises(ServiceAreaConfigError, match="not valid UTF-8 JSON"):
        load_service_area(write_config(tmp_path, config_bytes=b"{not json"))
    with pytest.raises(ServiceAreaConfigError, match="not valid UTF-8 JSON"):
        load_service_area(write_config(tmp_path / "b", boundary_bytes=b"\xff\xfe"))
    with pytest.raises(ServiceAreaConfigError, match="JSON object"):
        load_service_area(write_config(tmp_path / "c", config_bytes=b"[]"))


def test_entry_helper_disabled_entries_may_be_incomplete(tmp_path: Path) -> None:
    def add_pending(document: dict[str, Any]) -> None:
        document["pincodes"].append(entry("100009", "", enabled=False))

    config = load_service_area(write_config(tmp_path, edit_config=add_pending))
    assert "100009" not in config.areas


# --- Settings and startup ------------------------------------------------------------------------


def test_enforcement_is_off_by_default() -> None:
    settings = make_settings()
    assert settings.service_area_enforcement_enabled is False
    assert settings.service_area_config_path is None


def test_off_never_reads_the_config() -> None:
    app = create_app(make_settings(service_area_config_path="Z:/does/not/exist.json"), database=StubDatabase())
    assert app.state.service_area is None


def test_on_without_a_path_refuses_settings() -> None:
    with pytest.raises(ValidationError, match="SERVICE_AREA_CONFIG_PATH is required"):
        make_settings(service_area_enforcement_enabled=True)
    with pytest.raises(ValidationError, match="SERVICE_AREA_CONFIG_PATH is required"):
        make_settings(service_area_enforcement_enabled=True, service_area_config_path="  ")


@pytest.mark.parametrize("environment", ["development", "test"])
def test_on_with_an_invalid_config_refuses_startup(tmp_path: Path, environment: str) -> None:
    path = write_config(tmp_path, edit_config=_boundary("sha256", "0" * 64))
    with pytest.raises(RuntimeError, match="invalid service-area configuration"):
        create_app(make_settings(app_env=environment, service_area_enforcement_enabled=True,
                                 service_area_config_path=str(path)), database=StubDatabase())


def test_production_refuses_an_invalid_config_and_accepts_a_valid_one(tmp_path: Path) -> None:
    bad = write_config(tmp_path / "bad", edit_config=_set("approved_by", ""))
    with pytest.raises(RuntimeError, match="invalid service-area configuration.*approved_by"):
        create_production_app(StubDatabase(), settings={"service_area_enforcement_enabled": True,
                                                        "service_area_config_path": str(bad)})
    synthetic = write_config(tmp_path / "synthetic")  # F1 (handover 10F): SYNTHETIC boundaries never reach production
    with pytest.raises(RuntimeError, match="SYNTHETIC test data"):
        create_production_app(StubDatabase(), settings={"service_area_enforcement_enabled": True,
                                                        "service_area_config_path": str(synthetic)})

    def real_looking(document: dict[str, Any]) -> None:  # a stand-in for a documented dataset, not labelled synthetic
        document["boundaries"]["source"] = "unit-test stand-in dataset"
        document["boundaries"]["licence"] = "unit-test stand-in licence"

    good = write_config(tmp_path / "good", edit_config=real_looking)
    app = create_production_app(StubDatabase(), settings={"service_area_enforcement_enabled": True,
                                                          "service_area_config_path": str(good)})
    assert app.state.service_area is not None
    assert create_production_app(StubDatabase()).state.service_area is None  # production default: off


def test_on_with_no_enabled_pincode_refuses_startup(tmp_path: Path) -> None:
    def none_enabled(document: dict[str, Any]) -> None:
        disable(PIN_A)(document)
        disable(PIN_B)(document)

    path = write_config(tmp_path, edit_config=none_enabled)
    with pytest.raises(RuntimeError, match="no pincode is enabled"):
        create_app(make_settings(service_area_enforcement_enabled=True, service_area_config_path=str(path)),
                   database=StubDatabase())


def test_on_with_a_valid_config_loads_it(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    app = create_app(make_settings(service_area_enforcement_enabled=True, service_area_config_path=str(path)),
                     database=StubDatabase())
    assert [e.pincode for e in app.state.service_area.enabled] == [PIN_A, PIN_B]
