from pydantic import BaseModel, ConfigDict

from app.auth.identity import WorkforceType


class WorkerProfileResponse(BaseModel):
    """Maps to the Worker App's `WorkerProfile`."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    phone: str
    workforce_type: WorkforceType
    service_category: str
    active: bool
    # S1-T3 (CR-A11g): only while INSTANT_TEAMS_ENABLED (None = absent from the answer).
    partner_type: str | None = None
    team_role: str | None = None
