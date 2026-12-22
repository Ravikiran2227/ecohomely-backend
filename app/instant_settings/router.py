"""Admin-set Instant settings.

    GET  /operations/instant-settings          BO, IO, FO, FA, SA, AU, MK, DH(D3/D4/D7)
    PUT  /operations/instant-settings          SA, DH(D3)
    GET  /customer/instant/offers              the offers running today (IST)
"""

from datetime import timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from app.audit.service import record as audit
from app.customers.identity import CurrentCustomer
from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.instant_settings.models import InstantSetting
from app.instant_settings.service import InstantSettings, price_for, stored
from app.pricing import price_book
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

IST = timezone(timedelta(hours=5, minutes=30))
staff_router = APIRouter(prefix="/operations", tags=["operations"])
customer_router = APIRouter(prefix="/customer", tags=["customer"])

READ_ROLES = {R.BO, R.IO, R.FO, R.FA, R.SA, R.AU, R.MK}
Reader = Annotated[StaffActor, Depends(require_staff_role(*READ_ROLES, R.DH))]
Writer = Annotated[StaffActor, Depends(require_staff_role(R.SA, R.DH))]


def _can_write(actor: StaffActor) -> bool:
    return R.SA in actor.roles or acts_as_head_of(actor, Department.D3)


def _view(db: Any, actor: StaffActor) -> dict[str, Any]:
    settings, row = stored(db)
    packages = []
    for e in price_book._all(None):
        entry = price_for(db, e.package_id, e.version)
        packages.append({"package_id": e.package_id, "base_minor": entry.base_minor,
                         "additional_unit_minor": entry.additional_unit_minor})
    return {"version": 0 if row is None else row.version, "saved": row is not None, "can_edit": _can_write(actor),
            "packages": packages, "rules": settings.rules.model_dump(mode="json"),
            "offers": [o.model_dump(mode="json") for o in settings.offers],
            "updated_at": None if row is None else row.updated_at.isoformat(),
            "updated_by": None if row is None else row.updated_by}


@staff_router.get("/instant-settings")
def read(actor: Reader, db: DbSession) -> dict[str, Any]:
    if not (actor.roles & READ_ROLES or any(
            acts_as_head_of(actor, d) for d in (Department.D3, Department.D4, Department.D7))):
        raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                       details={"reason": "department_scope", "department": "D3/D4/D7"})
    return _view(db, actor)


class Update(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int
    settings: InstantSettings


@staff_router.put("/instant-settings")
def save(body: Update, actor: Writer, db: DbSession, now: Now) -> dict[str, Any]:
    if not _can_write(actor):
        raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                       details={"reason": "department_scope", "department": "D3"})
    row = db.get(InstantSetting, 1, with_for_update=True)
    current = 0 if row is None else row.version
    if body.expected_version != current:
        raise ApiError(ErrorCode.CONFLICT, "Someone else changed these settings; reload.",
                       details={"reason": "state_changed"})
    before = None if row is None else row.data
    data = body.settings.model_dump(mode="json")
    if row is None:
        row = InstantSetting(id=1, version=1, data=data, updated_by=actor.subject, updated_at=now)
        db.add(row)
    else:
        row.version, row.data, row.updated_by, row.updated_at = current + 1, data, actor.subject, now
    audit(db, kind="instant_settings.saved", actor=actor.subject, subject="instant_settings", now=now,
          roles=tuple(sorted(r.value for r in actor.roles)), department="D3", before=before, after=data)
    db.commit()
    return _view(db, actor)


@customer_router.get("/instant/offers")
def offers(_: CurrentCustomer, db: DbSession, now: Now) -> dict[str, Any]:
    today = now.astimezone(IST).date()
    return {"items": [{"title": o.title, "message": o.message, "ends_on": o.ends_on.isoformat()}
                      for o in stored(db)[0].offers if o.active and o.starts_on <= today <= o.ends_on]}
