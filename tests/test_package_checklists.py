"""Phase 8B-1: package-specific checklist templates, selected by the job's
package version; legacy jobs keep their category template. The checklist,
evidence and confirmation contracts are unchanged."""

import dataclasses

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.jobs.checklist_catalog import package_template, template_for, template_for_job
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.packages import catalog
from app.packages.catalog import PACKAGE_VERSIONS
from tests.conftest import VENDOR, bearer

JOBS = "/api/v1/worker/jobs"
JOB = "job-1001"  # seeded: Cleaning, assigned to the vendor w-1001
EVIDENCE = {"items": [{"type": "before", "reference": "mock://evidence/1.jpg"},
                      {"type": "after", "reference": "mock://evidence/2.jpg"}]}

BASIC = ["bath-01", "bath-02", "bath-03", "bath-04", "bath-05", "bath-06", "bath-07", "bath-13", "bath-14",
         "bath-15", "bath-16"]
FULL_DEEP = ["bath-01", "bath-02", "bath-03", "bath-04", "bath-05", "bath-06", "bath-08", "bath-09", "bath-10",
             "bath-13", "bath-14", "bath-15", "bath-16"]
HEAVY_DUTY = [*FULL_DEEP[:9], "bath-11", "bath-12", *FULL_DEEP[9:]]
REQUIRED = {
    "bathroom-basic": ["bath-01", "bath-03", "bath-05", "bath-07", "bath-15", "bath-16"],
    "bathroom-full-deep": ["bath-01", "bath-03", "bath-05", "bath-09", "bath-15", "bath-16"],
    "bathroom-heavy-duty": ["bath-01", "bath-03", "bath-05", "bath-09", "bath-15", "bath-16"],
}


def _make_package_job(db: Database, package_id: str, version: int = 1) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.service_category = "Bathroom Cleaning"
        job.package_id, job.package_version, job.quantity = package_id, version, 1
        job.status = JobStatus.IN_PROGRESS.value


def _ids(template: object) -> list[str]:
    return [item.id for item in template]  # type: ignore[attr-defined]


@pytest.mark.parametrize("version", PACKAGE_VERSIONS, ids=lambda v: v.package_id)
def test_every_package_version_has_its_template(version: catalog.PackageVersion) -> None:
    template = package_template(version.checklist_template)
    assert template is not None
    assert len(_ids(template)) == len(set(_ids(template)))
    assert [i.id for i in template if i.is_required] == REQUIRED[version.package_id]
    # Provisional internal titles: no instructions until approved.
    assert all(item.instruction is None for item in template)


def test_template_items_follow_the_approved_matrix() -> None:
    assert _ids(package_template("bathroom-basic-v1")) == BASIC
    assert _ids(package_template("bathroom-full-deep-v1")) == FULL_DEEP
    assert _ids(package_template("bathroom-heavy-duty-v1")) == HEAVY_DUTY


def test_legacy_category_templates_are_unchanged() -> None:
    legacy = Job(id="x", service_category="Cleaning", package_name="Deep Home Cleaning")
    assert template_for_job(legacy) == template_for("Cleaning")
    assert _ids(template_for("Cleaning")) == ["clean-1", "clean-2", "clean-3", "clean-4", "clean-5"]


def test_the_template_is_the_booked_version_not_the_current_one(monkeypatch: pytest.MonkeyPatch) -> None:
    v2 = dataclasses.replace(PACKAGE_VERSIONS[0], version=2, checklist_template="bathroom-full-deep-v1")
    monkeypatch.setattr(catalog, "PACKAGE_VERSIONS", (*PACKAGE_VERSIONS, v2))

    def job(version: int) -> Job:
        return Job(id="x", service_category="Bathroom Cleaning", package_name="Basic Bathroom Cleaning",
                   package_id="bathroom-basic", package_version=version, quantity=1)

    assert _ids(template_for_job(job(1))) == BASIC
    assert _ids(template_for_job(job(2))) == FULL_DEEP


def test_an_unknown_package_version_falls_back_to_the_category_lookup() -> None:
    orphan = Job(id="x", service_category="Bathroom Cleaning", package_name="?", package_id="gone",
                 package_version=9, quantity=1)
    assert template_for_job(orphan) == template_for("Bathroom Cleaning")


def test_the_worker_sees_the_package_template(api: TestClient, seeded_database: Database) -> None:
    _make_package_job(seeded_database, "bathroom-full-deep")
    body = api.get(f"{JOBS}/{JOB}/checklist", headers=VENDOR).json()
    assert body["submitted"] is False
    assert [i["id"] for i in body["items"]] == FULL_DEEP
    assert [i["id"] for i in body["items"] if i["is_required"]] == REQUIRED["bathroom-full-deep"]


def test_a_missing_required_item_is_rejected(api: TestClient, seeded_database: Database) -> None:
    _make_package_job(seeded_database, "bathroom-full-deep")
    items = [{"item_id": i, "completed": True} for i in REQUIRED["bathroom-full-deep"] if i != "bath-09"]
    response = api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json={"items": items})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"]["incomplete_required_items"] == ["bath-09"]


def test_a_category_item_is_unknown_on_a_package_job(api: TestClient, seeded_database: Database) -> None:
    _make_package_job(seeded_database, "bathroom-basic")
    items = [{"item_id": i, "completed": True} for i in REQUIRED["bathroom-basic"]]
    response = api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR,
                        json={"items": [*items, {"item_id": "clean-1", "completed": True}]})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"]["unknown_items"] == ["clean-1"]


def test_conditional_items_may_be_left_undone_with_notes_and_completion_continues(
        api: TestClient, seeded_database: Database) -> None:
    _make_package_job(seeded_database, "bathroom-heavy-duty")
    required = [{"item_id": i, "completed": True} for i in REQUIRED["bathroom-heavy-duty"]]
    undone = [{"item_id": "bath-08", "completed": False, "notes": "Natural stone: not scrubbed"},
              {"item_id": "bath-11", "completed": False, "notes": "No heavy scale"}]
    response = api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json={"items": [*required, *undone]})
    assert response.status_code == 200, response.text
    assert response.json()["job"]["status"] == "checklist_completed"
    rows = {i["id"]: i for i in response.json()["checklist"]["items"]}
    assert list(rows) == HEAVY_DUTY
    assert (rows["bath-08"]["title"], rows["bath-08"]["is_required"], rows["bath-08"]["is_completed"],
            rows["bath-08"]["notes"]) == ("Scrub reachable wall tiles and grout", False, False,
                                          "Natural stone: not scrubbed")
    # Unsubmitted conditional items are stored as not completed, as before.
    assert rows["bath-12"]["is_completed"] is False

    # Evidence and the customer confirmation are unchanged.
    assert api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=EVIDENCE).status_code == 200
    confirm = api.post(f"/api/v1/dev/customer/jobs/{JOB}/confirmation", headers=bearer(f"dev-customer:{JOB}"),
                       json={"decision": "confirmed"})
    assert confirm.status_code == 200, confirm.text


def test_package_evidence_still_needs_before_and_after(api: TestClient, seeded_database: Database) -> None:
    _make_package_job(seeded_database, "bathroom-basic")
    items = [{"item_id": i, "completed": True} for i in REQUIRED["bathroom-basic"]]
    assert api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json={"items": items}).status_code == 200
    only_after = {"items": [EVIDENCE["items"][1]]}
    response = api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=only_after)
    assert response.status_code == 422, response.text
