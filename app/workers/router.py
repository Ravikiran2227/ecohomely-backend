from typing import Any

from fastapi import APIRouter, Request

from app.workers.dependencies import CurrentWorkerRecord, DbSession
from app.workers.schemas import WorkerProfileResponse

router = APIRouter(prefix="/worker", tags=["worker"])


@router.get("/me", response_model=WorkerProfileResponse, response_model_exclude_none=True)
def read_my_profile(worker: CurrentWorkerRecord, request: Request, db: DbSession) -> Any:
    """The authenticated worker's own profile. Takes no worker id, so it can
    never return another worker's profile.

    S1-T3 (CR-A11g): while INSTANT_TEAMS_ENABLED also `partner_type` (solo | team) and `team_role` (none | owner |
    member); otherwise the shape is unchanged (the two keys are absent)."""
    profile = WorkerProfileResponse.model_validate(worker)
    if not request.app.state.settings.instant_teams_enabled or not worker.auth_subject:
        return profile
    from app.teams import service as teams

    membership = teams.membership_of(db, worker.auth_subject)
    return profile.model_copy(update={"partner_type": teams.partner_type_of(db, worker.auth_subject),
                                      "team_role": membership.role if membership is not None else "none"})
