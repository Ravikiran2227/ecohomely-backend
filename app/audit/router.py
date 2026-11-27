"""T2-M3: `GET /api/v1/operations/audit-events` (contract E-126; P4 row 33: DH, PA, SA, AU). NEW / RECONSTRUCTED.

Filters `actor`, `kind`, `subject`, `from`, `to` (ISO 8601), paging `limit` (1-100, default 50) and `offset`.
Newest first. SA, PA and AU read every event; a DH reads only the events of the departments they head (under the
interim scoping every department). Read only: nothing here writes, and no secret value is ever stored."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.audit.service import Filters, list_events
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.errors import ApiError, ErrorCode
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

READ_ROLES = (R.DH, R.PA, R.SA, R.AU)
ALL_DEPARTMENTS_ROLES = frozenset({R.SA, R.PA, R.AU})
Reader = Annotated[StaffActor, Depends(require_staff_role(*READ_ROLES))]
Text = Annotated[str | None, Query(min_length=1, max_length=128)]

router = APIRouter(prefix="/operations", tags=["audit"])


@router.get("/audit-events")
def audit_events(db: DbSession, actor: Reader, actor_filter: Annotated[Text, Query(alias="actor")] = None,
                 kind: Text = None, subject: Text = None,
                 since: Annotated[datetime | None, Query(alias="from")] = None,
                 until: Annotated[datetime | None, Query(alias="to")] = None,
                 limit: Annotated[int, Query(ge=1, le=100)] = 50,
                 offset: Annotated[int, Query(ge=0, le=100_000)] = 0) -> dict[str, Any]:
    since, until = (None if v is None else v if v.tzinfo else v.replace(tzinfo=UTC) for v in (since, until))
    if since is not None and until is not None and since > until:
        raise ApiError(ErrorCode.VALIDATION, "`from` must not be after `to`.", details={"reason": "range_invalid"})
    departments = None if actor.roles & ALL_DEPARTMENTS_ROLES else frozenset(d.value for d in actor.head_of)
    return list_events(db, Filters(actor=actor_filter, kind=kind, subject=subject, since=since, until=until),
                       departments=departments, limit=limit, offset=offset)
