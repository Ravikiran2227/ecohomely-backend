"""Versioned package catalog (Phase 8B-1) — the backend-owned definition of
package-based services. Code-defined; no administration interface.

Package-only services are deliberately NOT in `app.eligibility.catalog.
SERVICES`: that registry is the Worker App's service list (keep both in
sync) and drives eligibility, training, territory coverage and dispatch.
Until a later cross-app phase adds Bathroom Cleaning there, operations
cannot validate, skill, qualify or dispatch its jobs — so the customer
launch flag (`Settings.bathroom_cleaning_customer_enabled`) must stay off.

Rules:
- A version is immutable once defined: change anything by adding a new
  version (a job keeps the version it was booked with).
- Duration is server-owned: `duration_minutes(version, quantity)`.
- No prices, GST or customer content live here yet (content is not
  approved; see Phase 8A-3)."""

from dataclasses import dataclass

# Package-only services: id -> display name. The id follows the existing
# convention (`service_id_for`: the display name, lower-cased).
PACKAGE_SERVICES: dict[str, str] = {
    "bathroom cleaning": "Bathroom Cleaning",
}


@dataclass(frozen=True)
class PackageVersion:
    package_id: str
    version: int
    service_id: str
    display_name: str
    active: bool
    first_unit_minutes: int
    # None: no additional unit is defined, so `maximum_quantity` must be 1.
    additional_unit_minutes: int | None
    maximum_quantity: int
    checklist_template: str


# PROVISIONAL: first-unit durations (60 / 120 / 180 min) are proposals, NOT
# operationally validated. No additional-unit duration exists until timed
# trials, so quantity is limited to one bathroom per booking.
PACKAGE_VERSIONS: tuple[PackageVersion, ...] = (
    PackageVersion("bathroom-basic", 1, "bathroom cleaning", "Basic Bathroom Cleaning", True,
                   60, None, 1, "bathroom-basic-v1"),
    PackageVersion("bathroom-full-deep", 1, "bathroom cleaning", "Full Deep Bathroom Cleaning", True,
                   120, None, 1, "bathroom-full-deep-v1"),
    PackageVersion("bathroom-heavy-duty", 1, "bathroom cleaning", "Heavy-Duty Bathroom Cleaning", True,
                   180, None, 1, "bathroom-heavy-duty-v1"),
)


def _all(versions: tuple[PackageVersion, ...] | None) -> tuple[PackageVersion, ...]:
    # Read at call time (not bound as a default), so tests can swap the catalog.
    return PACKAGE_VERSIONS if versions is None else versions


def current_version(package_id: str, versions: tuple[PackageVersion, ...] | None = None
                    ) -> PackageVersion | None:
    """The highest version of `package_id` (active or not), or None."""
    matching = [v for v in _all(versions) if v.package_id == package_id]
    return max(matching, key=lambda v: v.version) if matching else None


def find_version(package_id: str, version: int, versions: tuple[PackageVersion, ...] | None = None
                 ) -> PackageVersion | None:
    """One exact version (for jobs booked with it), or None."""
    return next((v for v in _all(versions) if v.package_id == package_id and v.version == version), None)


def active_packages(service_id: str, versions: tuple[PackageVersion, ...] | None = None
                    ) -> list[PackageVersion]:
    """The current version of each of the service's packages, if active."""
    versions = _all(versions)
    ids = dict.fromkeys(v.package_id for v in versions if v.service_id == service_id)
    current = [current_version(package_id, versions) for package_id in ids]
    return [v for v in current if v is not None and v.active]


def duration_minutes(version: PackageVersion, quantity: int) -> int:
    """First unit, plus the additional-unit time for each further unit.
    The caller has already checked 1 <= quantity <= maximum_quantity."""
    if quantity == 1:
        return version.first_unit_minutes
    if version.additional_unit_minutes is None:
        raise ValueError(f"{version.package_id} v{version.version} defines no additional-unit duration.")
    return version.first_unit_minutes + (quantity - 1) * version.additional_unit_minutes


def launched_package_services(bathroom_cleaning_enabled: bool) -> dict[str, str]:
    """The package services customers may see and book now."""
    return dict(PACKAGE_SERVICES) if bathroom_cleaning_enabled else {}
