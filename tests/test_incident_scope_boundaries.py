"""Phase 2.8B: incident and scope-change workflows wait for owner decisions
(`docs/phase2_8b_incident_scope_change_decisions.md`, decision E).

Phase 2.8C / 2.8D: the incident and scope-change MVPs were approved and are
implemented (`app/incidents/`, `app/scope_changes/`) — exactly their
approved routes exist. Still pending:

- no escalation, add-on or other workflow API exists;
- the job state machine is unchanged — no incident, hold, pause or
  scope-review status exists, and nothing can pause a job.

These fail loudly if such an API or status appears without the decisions."""

import re

from app.jobs.enums import JobStatus
from app.jobs.transitions import ALLOWED_FROM
from app.main import create_app
from tests.conftest import StubDatabase, make_settings
from tests.production_auth import create_production_app

REASON = "Needs the owner decisions in docs/phase2_8b_incident_scope_change_decisions.md (decision E)."
WORKFLOW = re.compile(r"incident|scope[-_]?change|escalat|add[-_]?on", re.IGNORECASE)
# Phase 2.8C: the approved incident MVP, exactly (worker realm, and Operations in both realms).
# Phase 2.8D: the approved scope-change MVP, exactly.
APPROVED_SCOPE_CHANGE_ROUTES = {
    "/api/v1/worker/jobs/{job_id}/scope-changes", "/api/v1/worker/scope-changes",
    "/api/v1/worker/scope-changes/{scope_change_id}",
    *(f"/api/v1/{realm}operations/scope-changes{suffix}" for realm in ("", "dev/")
      for suffix in ("", "/{scope_change_id}", "/{scope_change_id}/decision")),
}
APPROVED_INCIDENT_ROUTES = {
    "/api/v1/worker/incident-contact", "/api/v1/worker/incidents", "/api/v1/worker/incidents/{incident_id}",
    "/api/v1/worker/incidents/{incident_id}/notes",
    *(f"/api/v1/{realm}operations/incidents{suffix}" for realm in ("", "dev/")
      for suffix in ("", "/{incident_id}", "/{incident_id}/notes", "/{incident_id}/status")),
}

# The job lifecycle as it stands (Phase 2.8B). A new status needs a decision.
STATUSES = {
    "requested", "validated", "ready_for_dispatch", "offered", "assigned", "accepted", "en_route", "arrived",
    "scope_confirmed", "in_progress", "checklist_completed", "evidence_submitted", "customer_confirmation",
    "quality_review", "re_clean_required", "quality_passed", "completed",
    "payment_pending", "cancelled", "no_show",  # Instant Cycle 2 (not holds or pauses)
}


def _paths() -> list[str]:
    development = create_app(make_settings(enable_dev_auth=True), database=StubDatabase())
    production = create_production_app(StubDatabase())
    return sorted(set(development.openapi()["paths"]) | set(production.openapi()["paths"]))


def test_only_the_approved_incident_and_scope_change_apis_exist() -> None:
    paths = _paths()
    assert "/api/v1/worker/jobs/{job_id}/confirm-scope" in paths  # the existing on-site scope confirmation
    assert {p for p in paths if WORKFLOW.search(p)} == APPROVED_INCIDENT_ROUTES | APPROVED_SCOPE_CHANGE_ROUTES, REASON


def test_the_job_state_machine_has_no_incident_hold_or_pause_status() -> None:
    assert {s.value for s in JobStatus} == STATUSES, REASON
    assert not [s for s in JobStatus if re.search(r"hold|pause|incident|block|scope_review", s.value)], REASON
    # Every transition target is an existing status; nothing new was wired in.
    assert set(ALLOWED_FROM) <= set(JobStatus)
