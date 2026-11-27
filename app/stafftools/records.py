"""Console request (T-141): the audit trail of one record.

    GET /operations/audit?record_type=&record_id=&limit=&offset=     AU, SA, PA (as E-126) and the heads of the
                                                                      record's departments

The existing E-126 read (`app.audit.service.list_events`, subject filter) with its role rules: SA, PA and AU read every
event; a DH reads only the events of the record's departments that they head (403 `department_scope` when none).
Values whose key names contact or secret data (phone, e-mail, address, token, otp, password, secret, signature, key)
are replaced by "[redacted]" wherever they appear in `before` / `after`."""

import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query

from app.audit.router import ALL_DEPARTMENTS_ROLES, READ_ROLES
from app.audit.service import PINCODE_SUBJECT_PREFIX, PRODUCT_DEPARTMENT, Filters, list_events
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.errors import ApiError, ErrorCode
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/operations", tags=["audit"])
RecordType = Literal["job", "customer", "partner", "ticket", "refund", "payout_batch", "review", "tolet_listing",
                     "pincode", "sos", "application", "staff"]
# The departments whose heads may read a record's trail (P4 charters). `staff`: SA, PA, AU only.
RECORD_DEPARTMENTS: dict[str, frozenset[str]] = {
    "job": frozenset({"D4", "D7", "D9", "D10"}), "customer": frozenset({"D1"}), "partner": frozenset({"D2", "D11"}),
    "ticket": frozenset({"D9"}), "refund": frozenset({"D7"}), "payout_batch": frozenset({"D7"}),
    "review": frozenset({"D10"}), "tolet_listing": frozenset({"D1"}),
    "pincode": frozenset(PRODUCT_DEPARTMENT.values()), "sos": frozenset({"D4"}), "application": frozenset({"D11"}),
    "staff": frozenset(),
}
SENSITIVE_KEY = re.compile(r"phone|e_?mail|address|token|otp|password|secret|signature|(^|_)key$", re.I)
RecordId = Annotated[str, Query(min_length=1, max_length=128, pattern=r"^\S+$")]


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "[redacted]" if SENSITIVE_KEY.search(str(k)) else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


@router.get("/audit")
def record_audit(actor: Annotated[StaffActor, Depends(require_staff_role(*READ_ROLES))], db: DbSession,
                 record_type: RecordType, record_id: RecordId,
                 limit: Annotated[int, Query(ge=1, le=100)] = 50,
                 offset: Annotated[int, Query(ge=0, le=100_000)] = 0) -> dict[str, Any]:
    if actor.roles & ALL_DEPARTMENTS_ROLES:
        departments = None
    else:
        departments = frozenset(d.value for d in actor.head_of) & RECORD_DEPARTMENTS[record_type]
        if not departments:
            raise ApiError(ErrorCode.FORBIDDEN, "You may read only the records of your own departments.",
                           details={"reason": "department_scope",
                                    "department": "/".join(sorted(RECORD_DEPARTMENTS[record_type])) or None})
    subject = f"{PINCODE_SUBJECT_PREFIX}{record_id}" if record_type == "pincode" else record_id
    page = list_events(db, Filters(subject=subject), departments=departments, limit=limit, offset=offset)
    page["items"] = [{**i, "before": redact(i["before"]), "after": redact(i["after"])} for i in page["items"]]
    return {**page, "record_type": record_type, "record_id": record_id}
