"""Phase 2.4C: the Operations re-clean routes.

    POST /api/v1/dev/operations/jobs/{job_id}/re-clean        create the linked follow-up
    GET  /api/v1/dev/operations/quality-issues/summary        unresolved quality issues (D24)

Re-mounted for production under `/api/v1/operations/...` like every other
Operations route (`app/api/production_routes.py`): Operations principals only
(Microsoft Entra staff with the `operations` grant in production,
`dev-operations:` tokens in development). The create route is mounted only
while `RE_CLEAN_WORKFLOW_ENABLED` is on; the summary is a read and always is.
No issue-close route exists in this phase."""

from fastapi import APIRouter, Response
from pydantic import BaseModel

from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.jobs.operations_router import OperationsJobResponse
from app.reclean.service import ReCleanRequest, create_re_clean, unresolved_issue_counts
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/dev/operations/jobs", tags=["dev operations"])
issues_router = APIRouter(prefix="/dev/operations/quality-issues", tags=["dev operations"])


@router.post("/{job_id}/re-clean", response_model=OperationsJobResponse, status_code=201)
def create(job_id: str, body: ReCleanRequest, actor: OperationsActor, db: DbSession, now: Now,
           response: Response) -> OperationsJobResponse:
    """201: the follow-up, READY_FOR_DISPATCH, unassigned, no offer (dispatch
    it explicitly). 200: a retry of the same request (the existing
    follow-up). 404 unknown job, or the issue is not this job's. 409
    (`details.reason`): `re_clean_exists`, `not_re_clean_required`,
    `issue_not_open`, `customer_required`, `service_definition_invalid`,
    `validation_failures`. 422 invalid body or schedule."""
    job, created = create_re_clean(db, job_id, body, actor.subject, now)
    if not created:
        response.status_code = 200
    return OperationsJobResponse.of(job)


class QualityIssueSummary(BaseModel):
    # Quality issues still awaiting an outcome: OPEN (awaiting an Operations
    # decision) and IN_PROGRESS (a follow-up re-clean exists). RESOLVED and
    # CLOSED issues, and jobs that merely stay RE_CLEAN_REQUIRED, never count.
    open: int
    in_progress: int
    unresolved: int


@issues_router.get("/summary", response_model=QualityIssueSummary)
def summary(_: OperationsActor, db: DbSession) -> QualityIssueSummary:
    counts = unresolved_issue_counts(db)
    open_count, in_progress = counts["open"], counts["in_progress"]
    return QualityIssueSummary(open=open_count, in_progress=in_progress, unresolved=open_count + in_progress)
