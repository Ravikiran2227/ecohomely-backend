"""T2-M3: writing and reading the staff audit log.

`record(...)` appends one `staff_audit_events` row in the caller's transaction (so an action and its audit row commit
or roll back together). `list_events(...)` is the E-126 read model: the generic staff events merged, newest first,
with the service-area audit events of migration 0027 (read only, never written here), filtered by actor, kind,
subject and time, and limited to the departments the reader may see."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.models import StaffAuditEvent
from app.service_area.status_models import ServiceAreaAuditEvent

SERVICE_AREA_KIND_PREFIX = "service_area."
PINCODE_SUBJECT_PREFIX = "pincode:"
# Service-area events belong to the department that runs the product (P4 charters: D3 Regular, D4 Instant).
PRODUCT_DEPARTMENT = {"regular": "D3", "instant": "D4"}


def record(db: Session, *, kind: str, actor: str, subject: str, now: datetime, roles: Iterable[str] = (),
           department: str | None = None, reason_code: str | None = None, before: dict[str, Any] | None = None,
           after: dict[str, Any] | None = None) -> StaffAuditEvent:
    event = StaffAuditEvent(kind=kind, actor=actor, actor_roles=",".join(sorted({str(r) for r in roles})),
                            subject=subject, department=department, reason_code=reason_code, before=before,
                            after=after, created_at=now)
    db.add(event)
    db.flush()
    return event


def last_event_at(db: Session, *, kind: str, actor: str) -> datetime | None:
    value = db.scalar(select(func.max(StaffAuditEvent.created_at)).where(StaffAuditEvent.kind == kind,
                                                                       StaffAuditEvent.actor == actor))
    return None if value is None else _utc(value)


@dataclass(frozen=True)
class Filters:
    actor: str | None = None
    kind: str | None = None
    subject: str | None = None
    since: datetime | None = None
    until: datetime | None = None


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat()


def _staff_item(event: StaffAuditEvent) -> dict[str, Any]:
    return {"id": f"st-{event.id}", "source": "staff", "kind": event.kind, "actor": event.actor,
            "actor_roles": [r for r in event.actor_roles.split(",") if r], "subject": event.subject,
            "department": event.department, "reason_code": event.reason_code, "before": event.before,
            "after": event.after, "created_at": _iso(event.created_at)}


def _service_area_item(event: ServiceAreaAuditEvent) -> dict[str, Any]:
    before = None if event.from_status is None else {"status": event.from_status}
    after = None if event.to_status is None else {"status": event.to_status}
    if event.change_id is not None:
        after = {**(after or {}), "change_id": f"ps-{event.change_id}"}
    return {"id": f"sa-{event.id}", "source": "service_area", "kind": SERVICE_AREA_KIND_PREFIX + event.event_type,
            "actor": event.actor_id, "actor_roles": [], "subject": PINCODE_SUBJECT_PREFIX + event.pincode,
            "department": PRODUCT_DEPARTMENT.get(event.product or ""), "reason_code": event.reason,
            "before": before, "after": after, "created_at": _iso(event.created_at)}


def _staff_query(filters: Filters, departments: frozenset[str] | None):  # type: ignore[no-untyped-def]
    query = select(StaffAuditEvent)
    if filters.actor is not None:
        query = query.where(StaffAuditEvent.actor == filters.actor)
    if filters.kind is not None:
        query = query.where(StaffAuditEvent.kind == filters.kind)
    if filters.subject is not None:
        query = query.where(StaffAuditEvent.subject == filters.subject)
    if filters.since is not None:
        query = query.where(StaffAuditEvent.created_at >= filters.since)
    if filters.until is not None:
        query = query.where(StaffAuditEvent.created_at <= filters.until)
    if departments is not None:
        query = query.where(StaffAuditEvent.department.in_(sorted(departments)))
    return query


def _service_area_query(filters: Filters, departments: frozenset[str] | None):  # type: ignore[no-untyped-def]
    """None when the filters exclude every service-area event."""
    query = select(ServiceAreaAuditEvent)
    if filters.kind is not None:
        if not filters.kind.startswith(SERVICE_AREA_KIND_PREFIX):
            return None
        query = query.where(ServiceAreaAuditEvent.event_type == filters.kind[len(SERVICE_AREA_KIND_PREFIX):])
    if filters.subject is not None:
        if not filters.subject.startswith(PINCODE_SUBJECT_PREFIX):
            return None
        query = query.where(ServiceAreaAuditEvent.pincode == filters.subject[len(PINCODE_SUBJECT_PREFIX):])
    if filters.actor is not None:
        query = query.where(ServiceAreaAuditEvent.actor_id == filters.actor)
    if filters.since is not None:
        query = query.where(ServiceAreaAuditEvent.created_at >= filters.since)
    if filters.until is not None:
        query = query.where(ServiceAreaAuditEvent.created_at <= filters.until)
    if departments is not None:
        products = sorted(p for p, d in PRODUCT_DEPARTMENT.items() if d in departments)
        if not products:
            return None
        query = query.where(ServiceAreaAuditEvent.product.in_(products))
    return query


def list_events(db: Session, filters: Filters, *, departments: frozenset[str] | None, limit: int,
                offset: int) -> dict[str, Any]:
    """`departments=None`: every event (SA, PA, AU); otherwise only events of those departments (a DH)."""
    window = offset + limit
    items: list[tuple[datetime, int, dict[str, Any]]] = []
    total = 0
    staff = _staff_query(filters, departments)
    total += db.scalar(select(func.count()).select_from(staff.subquery())) or 0
    for event in db.scalars(staff.order_by(StaffAuditEvent.created_at.desc(), StaffAuditEvent.id.desc())
                            .limit(window)):
        items.append((_utc(event.created_at), event.id, _staff_item(event)))
    service_area = _service_area_query(filters, departments)
    if service_area is not None:
        total += db.scalar(select(func.count()).select_from(service_area.subquery())) or 0
        for sa_event in db.scalars(service_area.order_by(ServiceAreaAuditEvent.created_at.desc(),
                                                         ServiceAreaAuditEvent.id.desc()).limit(window)):
            items.append((_utc(sa_event.created_at), sa_event.id, _service_area_item(sa_event)))
    items.sort(key=lambda entry: (entry[0], entry[2]["source"], entry[1]), reverse=True)
    page: Sequence[dict[str, Any]] = [item for _, _, item in items[offset:window]]
    return {"items": list(page), "limit": limit, "offset": offset, "total": total, "has_more": window < total}
