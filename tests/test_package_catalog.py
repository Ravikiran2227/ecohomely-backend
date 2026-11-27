"""Phase 8B-1: the code-defined, versioned package catalog."""

import dataclasses

import pytest

from app.customers.service import BOOKING_POLICY
from app.eligibility.catalog import SERVICES
from app.packages import catalog
from app.packages.catalog import PACKAGE_SERVICES, PACKAGE_VERSIONS, PackageVersion


def test_version_one_is_pinned() -> None:
    """Versions are immutable: changing any v1 value must fail here — add a
    new version instead."""
    assert [dataclasses.astuple(v) for v in PACKAGE_VERSIONS if v.version == 1] == [
        ("bathroom-basic", 1, "bathroom cleaning", "Basic Bathroom Cleaning", True, 60, None, 1,
         "bathroom-basic-v1"),
        ("bathroom-full-deep", 1, "bathroom cleaning", "Full Deep Bathroom Cleaning", True, 120, None, 1,
         "bathroom-full-deep-v1"),
        ("bathroom-heavy-duty", 1, "bathroom cleaning", "Heavy-Duty Bathroom Cleaning", True, 180, None, 1,
         "bathroom-heavy-duty-v1"),
    ]


def test_versions_are_unique_and_frozen() -> None:
    keys = [(v.package_id, v.version) for v in PACKAGE_VERSIONS]
    assert len(keys) == len(set(keys))
    with pytest.raises(dataclasses.FrozenInstanceError):
        PACKAGE_VERSIONS[0].active = False  # type: ignore[misc]


@pytest.mark.parametrize("version", PACKAGE_VERSIONS, ids=lambda v: f"{v.package_id}-v{v.version}")
def test_every_version_fits_the_booking_policy(version: PackageVersion) -> None:
    assert version.service_id in PACKAGE_SERVICES
    assert version.maximum_quantity >= 1
    # No additional-unit duration: one unit only.
    if version.additional_unit_minutes is None:
        assert version.maximum_quantity == 1
    for quantity in range(1, version.maximum_quantity + 1):
        minutes = catalog.duration_minutes(version, quantity)
        assert BOOKING_POLICY.min_duration_minutes <= minutes <= BOOKING_POLICY.max_duration_minutes


def test_package_services_stay_out_of_the_worker_service_registry() -> None:
    """Phase 8B-1: Bathroom Cleaning is package-only; the four-service
    registry (Worker App, eligibility, dispatch) is unchanged."""
    assert set(PACKAGE_SERVICES).isdisjoint(SERVICES)
    assert list(SERVICES) == ["cleaning", "electrical", "ac servicing", "plumbing"]


def test_duration_is_first_unit_plus_additional_units() -> None:
    one = PackageVersion("p", 1, "bathroom cleaning", "P", True, 60, None, 1, "t")
    assert catalog.duration_minutes(one, 1) == 60
    with pytest.raises(ValueError):
        catalog.duration_minutes(one, 2)
    many = PackageVersion("p", 2, "bathroom cleaning", "P", True, 60, 40, 3, "t")
    assert [catalog.duration_minutes(many, q) for q in (1, 2, 3)] == [60, 100, 140]


def test_lookups_use_the_current_version_and_skip_inactive_ones() -> None:
    versions = (
        PackageVersion("a", 1, "s", "A1", True, 60, None, 1, "t"),
        PackageVersion("a", 2, "s", "A2", True, 90, None, 1, "t"),
        PackageVersion("b", 1, "s", "B1", False, 60, None, 1, "t"),
    )
    assert catalog.current_version("a", versions).display_name == "A2"  # type: ignore[union-attr]
    assert catalog.current_version("missing", versions) is None
    assert catalog.find_version("a", 1, versions).display_name == "A1"  # type: ignore[union-attr]
    assert catalog.find_version("a", 3, versions) is None
    assert [v.display_name for v in catalog.active_packages("s", versions)] == ["A2"]


def test_package_services_are_launched_only_by_the_flag() -> None:
    assert catalog.launched_package_services(False) == {}
    assert catalog.launched_package_services(True) == {"bathroom cleaning": "Bathroom Cleaning"}
