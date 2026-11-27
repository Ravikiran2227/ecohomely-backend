"""Phase 2: the production Operations and Quality API.

The handlers, request/response contracts, business rules, state transitions
and job events are EXACTLY those already served under `/api/v1/dev/...`: each
route is re-mounted here under a production path. Only the identity realm
differs, and the matched path selects it (`app/auth/dev_actors.require_role`):

    /api/v1/dev/operations/...      → /api/v1/operations/...
    /api/v1/dev/dispatch/...        → /api/v1/operations/dispatch/...

plus the production-native Quality API (`app/quality/router.py`: review queue,
review packet, decision with a redacted job) and `GET /api/v1/staff/me`.

Production routes accept only verified Microsoft Entra ID staff with the
explicit role each handler requires (Operations or Quality Reviewer); the
`/dev/...` routes accept only the unsigned dev principals and are never
mounted in production.

Deliberately NOT re-mounted (development simulators of other principals):
`/dev/customer/jobs...` (Module 54 dev intake — production customers use
`/api/v1/customer/...`) and `/dev/customer/jobs/{id}/confirmation` (the
per-job dev customer decision — production customers decide through
`/api/v1/customer/jobs/{id}/confirmation`).
"""

from collections.abc import Callable, Iterable

from fastapi import APIRouter
from fastapi.routing import APIRoute

from app.auth.dev_actors import REALM_ATTRIBUTE, STAFF_REALM
from app.availability.router import dev_router as availability_operations
from app.dispatch.operations_router import router as dispatch_context_operations
from app.dispatch.router import router as dispatch_operations
from app.eligibility.router import dev_router as eligibility_operations
from app.evidence.router import operations_dev_router as evidence_operations
from app.evidence.router import quality_router as evidence_quality_production
from app.incidents.router import dev_operations_router as incident_operations
from app.scope_changes.router import dev_operations_router as scope_change_operations
from app.intake.operations_router import router as intake_operations
from app.jobs.operations_router import router as jobs_operations
from app.offers.operations_router import router as offers_operations
from app.quality.router import router as quality_production
from app.reclean.operations_router import issues_router as quality_issue_operations
from app.reclean.operations_router import router as re_clean_operations
from app.dispatch.direct_router import router as direct_assignment_production
from app.dispatch.scheduled_router import router as scheduled_jobs_production  # S1-T2: E-140
from app.service_area.router import operations_router as service_area_production
from app.staff.router import router as staff_production
from app.schedule.router import dev_router as schedule_operations
from app.territories.router import dev_router as territories_operations
from app.training.router import dev_router as training_operations
from app.workers.operations_router import dev_router as worker_identity_operations
from app.cancellations.router import operations_router as cancellation_operations
from app.payments.router import operations_router as payment_operations

OPERATIONS_TAG = "operations"
QUALITY_TAG = "quality"

# (dev router, dev path prefix, production path prefix, which routes)
_ALL: Callable[[APIRoute], bool] = lambda route: True  # noqa: E731
_MAPPINGS: list[tuple[APIRouter, str, str, Callable[[APIRoute], bool], str]] = [
    (router, "/dev/operations", "/operations", _ALL, OPERATIONS_TAG)
    for router in (availability_operations, eligibility_operations, training_operations, territories_operations,
                   schedule_operations, jobs_operations, dispatch_context_operations, intake_operations,
                   offers_operations, worker_identity_operations, quality_issue_operations,
                   evidence_operations,  # Phase 2.5B: signed evidence reads
                   incident_operations,  # Phase 2.8C: the incident queue
                   scope_change_operations)  # Phase 2.8D: scope-change decisions
] + [
    (dispatch_operations, "/dev/dispatch", "/operations/dispatch", _ALL, OPERATIONS_TAG),
]
# Phase 2.1: the Quality API (`app/quality/router.py`: queue, review packet and a
# decision returning a REDACTED job) and `/staff/me` are production-native
# routers, so the dev quality decision route is no longer re-mounted here.
_NATIVE: list[APIRouter] = [quality_production, staff_production, service_area_production, direct_assignment_production,  # T-M1a: E-33..E-35, E-120/121
                            evidence_quality_production,  # Phase 2.5B: reviewer signed evidence reads
                            scheduled_jobs_production]  # S1-T2: E-140 (at /operations/scheduled-jobs)


def _routes(router: APIRouter) -> Iterable[APIRoute]:
    return (route for route in router.routes if isinstance(route, APIRoute))


# Phase 2.4C: the re-clean command, only while RE_CLEAN_WORKFLOW_ENABLED is on.
_RE_CLEAN: tuple[APIRouter, str, str, Callable[[APIRoute], bool], str] = (
    re_clean_operations, "/dev/operations", "/operations", _ALL, OPERATIONS_TAG)


# Instant Cycle 2: payments/refunds and cancel/no-show, only while their flags are on.
_PAYMENTS: tuple[APIRouter, str, str, Callable[[APIRoute], bool], str] = (
    payment_operations, "/dev/operations", "/operations", _ALL, OPERATIONS_TAG)
_CANCELLATION: tuple[APIRouter, str, str, Callable[[APIRoute], bool], str] = (
    cancellation_operations, "/dev/operations", "/operations", _ALL, OPERATIONS_TAG)


# T-M2b (contract S1): while INSTANT_GATES_ENFORCED, the onboarding routes below are served by the P4-role versions in
# `app.gates.router` (VO, TR, IO / DH) at the same production paths, so the earlier `operations`-role handlers are skipped.
SUPERSEDED_BY_GATES: frozenset[tuple[str, str]] = frozenset({
    ("/dev/operations/worker-applications", "GET"),
    ("/dev/operations/worker-applications/{application_id}", "GET"),
    ("/dev/operations/worker-applications/{application_id}/start-review", "POST"),
    ("/dev/operations/worker-applications/{application_id}/documents/{doc_type}/decision", "POST"),
    ("/dev/operations/worker-applications/{application_id}/decision", "POST"),
    ("/dev/operations/workers/{worker_id}/activation", "GET"),
    ("/dev/operations/workers/{worker_id}/activation", "POST"),
    ("/dev/operations/workers/{worker_id}/training", "POST"),
    ("/dev/operations/training/{assignment_id}/assessment", "POST"),
    ("/dev/operations/jobs/{job_id}/cancel", "POST"),  # T-M3: E-92 with the P4 roles (IO, DH of D4)
})


# CR-B-C1-1 (PM-01, fixed 23 Nov 2026). Two different things wanted `/operations/notifications`:
#
#   * `app.notifications.router.dev_operations_router` — the operations-realm DELIVERY LOG. One row per
#     push/SMS attempt, with device, outcome and error code. Re-mounted here from `/dev/operations`.
#   * `app.workspace.parity_b` — PM-01, the per-person STAFF FEED behind the console's bell, derived on
#     every read (T-159).
#
# The delivery log was registered first, so FastAPI matched it and PM-01 never ran: the feed reached
# `ops_notifications` and `/count` reached `ops_notification` with "count" bound as a notification id.
# Both demand the operations role, so every other staff member got
# `403 Only the operations may make this decision.` The console is wired to the contract paths, so it
# showed that refusal with its request id.
#
# The contract owns `/operations/notifications` (MVP_API_CONTRACT PM-01), so the delivery log is not
# re-mounted there. It is unchanged and still served at `/dev/operations/notifications`.
SUPERSEDED_BY_CONTRACT: frozenset[tuple[str, str]] = frozenset({
    ("/dev/operations/notifications", "GET"),
    ("/dev/operations/notifications/{notification_id}", "GET"),
})


def production_router(re_clean_enabled: bool = False, payments_enabled: bool = False,
                      cancellation_enabled: bool = False, cycle3: Iterable[APIRouter] = (),
                      gates_enforced: bool = False) -> APIRouter:
    """The production Operations / Quality routes (prefix-less; mounted under
    `/api/v1`)."""
    production = APIRouter()
    optional = [*([_RE_CLEAN] if re_clean_enabled else []), *([_PAYMENTS] if payments_enabled else []),
                *([_CANCELLATION] if cancellation_enabled else []),
                # Instant Cycle 3: the enabled `/dev/operations` routers (`app.main._cycle3_operations_routers`).
                *((router, "/dev/operations", "/operations", _ALL, OPERATIONS_TAG) for router in cycle3)]
    for router, dev_prefix, production_prefix, include, tag in [*_MAPPINGS, *optional]:
        for route in _routes(router):
            if not include(route):
                continue
            if gates_enforced and any((route.path, method) in SUPERSEDED_BY_GATES for method in (route.methods or ())):
                continue
            if any((route.path, method) in SUPERSEDED_BY_CONTRACT for method in (route.methods or ())):
                continue  # CR-B-C1-1: the contract owns this production path; see the note above.
            if not route.path.startswith(dev_prefix):
                raise RuntimeError(f"Unexpected route {route.path} in a {dev_prefix} router.")
            production.add_api_route(
                production_prefix + route.path[len(dev_prefix):],
                route.endpoint,
                methods=sorted(route.methods or []),
                response_model=route.response_model,
                status_code=route.status_code,
                tags=[tag],
                dependencies=list(route.dependencies),
                summary=route.summary,
                description=route.description,
                response_description=route.response_description,
                responses=dict(route.responses),
                deprecated=route.deprecated,
                response_model_include=route.response_model_include,
                response_model_exclude=route.response_model_exclude,
                response_model_by_alias=route.response_model_by_alias,
                response_model_exclude_unset=route.response_model_exclude_unset,
                response_model_exclude_defaults=route.response_model_exclude_defaults,
                response_model_exclude_none=route.response_model_exclude_none,
                include_in_schema=route.include_in_schema,
                response_class=route.response_class,
                name=f"production_{route.name}",
            )
            # Explicit realm tag: these routes accept staff identities only.
            setattr(production.routes[-1], REALM_ATTRIBUTE, STAFF_REALM)
    for native in _NATIVE:
        production.include_router(native)
    from app.gates.router import staff_new_router as gates_new_staff, staff_router as gates_staff

    from app.tracking.router import operations_router as tracking_operations

    from app.ratings.router import operations_router as ratings_operations

    production.include_router(tracking_operations)  # T-M2b: E-65 (tracking read), E-67 (arrival override)
    production.include_router(ratings_operations)  # T-M3: E-90c (both ratings and the partner aggregate)
    from app.support.router import staff_router as support_staff
    from app.support.workboard import router as workboard

    production.include_router(support_staff)  # T-I: E-125 tickets for staff
    production.include_router(workboard)  # T-I: E-122 My work, E-123 command centre
    if cancellation_enabled and gates_enforced:
        from app.cancellations.router import staff_cancel_router

        production.include_router(staff_cancel_router)  # T-M3: E-92 cancel with the refund path by stage
    if payments_enabled:
        from app.refunds.router import router as refund_requests

        production.include_router(refund_requests)  # T-M3: E-95 refund requests, two-person decision (E-96)
    production.include_router(gates_new_staff)  # T-M2b: E-01 (gate 1), E-41 (KYC file read)
    if gates_enforced:
        production.include_router(gates_staff)  # T-M2b: E-06 to E-09, E-12, E-14, E-15 with the P4 roles
    for route in _routes(production):
        setattr(route, REALM_ATTRIBUTE, STAFF_REALM)
    return production
