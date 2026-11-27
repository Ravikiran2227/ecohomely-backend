"""Server copy of the Worker App's `ChecklistCatalog` (same ids, titles and
required flags). The server decides which items are required; the app's
copy only drives its UI. Keep both in sync."""

from dataclasses import dataclass
from typing import Protocol

from app.packages.catalog import find_version


@dataclass(frozen=True)
class ChecklistTemplateItem:
    id: str
    title: str
    instruction: str | None = None
    is_required: bool = True


_TEMPLATES: dict[str, tuple[ChecklistTemplateItem, ...]] = {
    "cleaning": (
        ChecklistTemplateItem("clean-1", "Dust all surfaces",
                              "Include shelves, window sills, and fixtures."),
        ChecklistTemplateItem("clean-2", "Mop all floors"),
        ChecklistTemplateItem("clean-3", "Clean bathroom fixtures", "Sink, toilet, and shower/tub."),
        ChecklistTemplateItem("clean-4", "Empty trash bins"),
        ChecklistTemplateItem("clean-5", "Wipe down kitchen counters", is_required=False),
    ),
    "electrical": (
        ChecklistTemplateItem("elec-1", "Switch off mains before starting",
                              "Confirm with a voltage tester."),
        ChecklistTemplateItem("elec-2", "Inspect wiring for damage"),
        ChecklistTemplateItem("elec-3", "Test the repaired/installed fixture"),
        ChecklistTemplateItem("elec-4", "Restore power and verify", "Check nearby outlets too."),
        ChecklistTemplateItem("elec-5", "Tidy up work area", is_required=False),
    ),
    "ac servicing": (
        ChecklistTemplateItem("ac-1", "Clean air filters"),
        ChecklistTemplateItem("ac-2", "Check refrigerant level"),
        ChecklistTemplateItem("ac-3", "Clean condenser/evaporator coils"),
        ChecklistTemplateItem("ac-4", "Test cooling performance",
                              "Run for 10 minutes and confirm target temperature."),
        ChecklistTemplateItem("ac-5", "Clean outdoor unit", is_required=False),
    ),
}

_DEFAULT_TEMPLATE: tuple[ChecklistTemplateItem, ...] = (
    ChecklistTemplateItem("generic-1", "Complete requested work"),
    ChecklistTemplateItem("generic-2", "Clean up work area"),
)


def template_for(service_category: str) -> tuple[ChecklistTemplateItem, ...]:
    """Case-insensitive lookup; unknown categories get the default template."""
    return _TEMPLATES.get(service_category.strip().lower(), _DEFAULT_TEMPLATE)


# --- Phase 8B-1: package templates -----------------------------------------
#
# Selected by the job's package version (`app/packages/catalog.py`), not by
# category. Titles are PROVISIONAL INTERNAL titles from the Phase 8A-3
# proposal: not approved for customers (no launch with them), and no
# instructions until approved. Conditional tasks use the existing contract
# only: `is_required=False`, left unticked with a note when they don't apply
# or the surface doesn't allow them. Not yet in the Worker App's catalog.


def _bath(number: int, title: str, required: bool) -> ChecklistTemplateItem:
    return ChecklistTemplateItem(f"bath-{number:02d}", title, None, required)


_BATH_CHECK = _bath(1, "Check the bathroom and ventilate where possible", True)
_BATH_ITEMS = _bath(2, "Move customer items and put them back, where agreed", False)
_BATH_BASIN = _bath(3, "Clean the washbasin and taps", True)
_BATH_MIRROR = _bath(4, "Clean the mirror, if present", False)
_BATH_TOILET = _bath(5, "Clean and disinfect the toilet", True)
_BATH_SHOWER = _bath(6, "Clean the shower area or bathtub, if present", False)
_BATH_WIPE_TILES = _bath(7, "Wipe reachable wall tiles", True)
_BATH_SCRUB_TILES = _bath(8, "Scrub reachable wall tiles and grout", False)
_BATH_SOAP_SCUM = _bath(9, "Remove soap scum", True)
_BATH_WATER_MARKS = _bath(10, "Treat hard-water marks where the surface allows", False)
_BATH_SCALE = _bath(11, "Treat heavy scale where the surface allows", False)
_BATH_STAINS = _bath(12, "Treat stains where possible", False)
_BATH_COBWEBS = _bath(13, "Remove reachable cobwebs, if any", False)
_BATH_BIN = _bath(14, "Empty the bin, if safe", False)
_BATH_FLOOR = _bath(15, "Clean the floor", True)
_BATH_FINAL = _bath(16, "Final check, floor left dry", True)

_PACKAGE_TEMPLATES: dict[str, tuple[ChecklistTemplateItem, ...]] = {
    "bathroom-basic-v1": (
        _BATH_CHECK, _BATH_ITEMS, _BATH_BASIN, _BATH_MIRROR, _BATH_TOILET, _BATH_SHOWER, _BATH_WIPE_TILES,
        _BATH_COBWEBS, _BATH_BIN, _BATH_FLOOR, _BATH_FINAL,
    ),
    "bathroom-full-deep-v1": (
        _BATH_CHECK, _BATH_ITEMS, _BATH_BASIN, _BATH_MIRROR, _BATH_TOILET, _BATH_SHOWER, _BATH_SCRUB_TILES,
        _BATH_SOAP_SCUM, _BATH_WATER_MARKS, _BATH_COBWEBS, _BATH_BIN, _BATH_FLOOR, _BATH_FINAL,
    ),
    "bathroom-heavy-duty-v1": (
        _BATH_CHECK, _BATH_ITEMS, _BATH_BASIN, _BATH_MIRROR, _BATH_TOILET, _BATH_SHOWER, _BATH_SCRUB_TILES,
        _BATH_SOAP_SCUM, _BATH_WATER_MARKS, _BATH_SCALE, _BATH_STAINS, _BATH_COBWEBS, _BATH_BIN, _BATH_FLOOR,
        _BATH_FINAL,
    ),
}


class _JobLike(Protocol):
    service_category: str
    package_id: str | None
    package_version: int | None


def package_template(name: str) -> tuple[ChecklistTemplateItem, ...] | None:
    return _PACKAGE_TEMPLATES.get(name)


def template_for_job(job: _JobLike) -> tuple[ChecklistTemplateItem, ...]:
    """A package-based job: its package VERSION's template (the version it was
    booked with, not the current one). Any other job: `template_for` its
    category, exactly as before. A package version unknown to this catalog
    (never expected) falls back to the category lookup."""
    if job.package_id is not None and job.package_version is not None:
        version = find_version(job.package_id, job.package_version)
        template = package_template(version.checklist_template) if version is not None else None
        if template is not None:
            return template
    return template_for(job.service_category)
