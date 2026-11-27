"""Dynamic content management (handover v1.32 10P item 4, OS 3.8; NEW / RECONSTRUCTED, CR-T85, CR-T86). Behind
DYNAMIC_CONTENT_ENABLED.

Staff realm (authors: SM, MK; reviewers: the head of D13 or of D8, never the author or the submitter):
    GET  /operations/content-slots
    POST /operations/content-items                         author -> draft
    GET  /operations/content-items?status=&slot=           authors, heads of D8/D13, SA, AU (with counters)
    PATCH /operations/content-items/{id}                   author roles; draft or rejected only (`version` CAS)
    POST /operations/content-items/{id}/submit             author roles: draft -> in_review
    POST /operations/content-items/{id}/decision           reviewer: approve -> published, reject -> rejected (reason)
    POST /operations/content-items/{id}/deactivate         author roles or a head; one person, immediate (reason)
Public (the apps, no sign-in; like `/app-config`):
    GET  /app-content/{slot}?pincode=&service=             live published items of the slot (max per slot)
    POST /app-content/{item_id}/events {type: impression|click}   counted per item and IST day; live items only

Queue kind `content_review` (D13; the heads of D13 decide). Every staff action is audited (D13)."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, Path, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, require_staff_role
from app.content.models import ContentCounter, ContentItem
from app.content.models import ContentStatus as S
from app.content.slots import SLOTS
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.schedule.service import SCHEDULE_TIMEZONE
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workspace.router import heads

router = APIRouter(prefix="/operations", tags=["operations"])
public_router = APIRouter(prefix="/app-content", tags=["app-content"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
DEPARTMENT = "D13"
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
Pincode = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{5}$")]
ServiceCode = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=100)]


def _refuse(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).astimezone(UTC).isoformat()


def _author(actor: StaffActor) -> bool:
    return bool(actor.roles & {R.SM, R.MK})


def _reviewer(actor: StaffActor) -> bool:
    return heads(actor, "D13") or heads(actor, "D8")


def _viewer(actor: StaffActor) -> bool:
    return _author(actor) or _reviewer(actor) or bool(actor.roles & {R.SA, R.AU})


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise _refuse(ErrorCode.FORBIDDEN, message, "department_scope", department=DEPARTMENT)


def _log(db: Session, kind: str, actor: StaffActor, subject: str, now: datetime, **extra: Any) -> None:
    audit(db, kind=kind, actor=actor.subject, subject=subject, now=now,
          roles=tuple(sorted(r.value for r in actor.roles)), department=DEPARTMENT, **extra)


def _url(value: str | None, *, deep_link: bool) -> str | None:
    """https only (no credentials, no fragment); a link may also be an `ecohomely://` app deep link."""
    if value is None:
        return None
    parts = urlsplit(value)
    if deep_link and parts.scheme == "ecohomely" and not parts.username and not parts.password:
        return value
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment \
            or "@" in parts.netloc:
        raise ValueError("must be an https:// URL without credentials" + (" or an ecohomely:// link" if deep_link
                                                                           else ""))
    return value


class ItemBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_type: Literal["banner", "offer", "announcement"]
    slot: Annotated[str, StringConstraints(max_length=48)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    body: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    image_url: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    link_url: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    pincodes: Annotated[list[Pincode], Field(min_length=1, max_length=200)] | None = None
    services: Annotated[list[ServiceCode], Field(min_length=1, max_length=20)] | None = None
    start_at: AwareDatetime
    end_at: AwareDatetime
    priority: Annotated[int, Field(ge=0, le=100)] = 50

    @field_validator("image_url")
    @classmethod
    def _image(cls, value: str | None) -> str | None:
        return _url(value, deep_link=False)

    @field_validator("link_url")
    @classmethod
    def _link(cls, value: str | None) -> str | None:
        return _url(value, deep_link=True)


class ItemPatch(ItemBody):
    version: Annotated[int, Field(ge=1)]


def _check(body: ItemBody) -> None:
    slot = SLOTS.get(body.slot)
    if slot is None:
        raise _refuse(ErrorCode.VALIDATION, "No such app slot.", "slot_unknown", allowed=sorted(SLOTS))
    if body.content_type not in slot.types:
        raise _refuse(ErrorCode.VALIDATION, "This slot does not show this type.", "type_not_allowed_in_slot",
                      allowed=list(slot.types))
    if body.end_at <= body.start_at:
        raise _refuse(ErrorCode.VALIDATION, "The end must be after the start.", "window_invalid")


def _counts(db: Session, ids: list[str]) -> dict[str, tuple[int, int]]:
    if not ids:
        return {}
    rows = db.execute(select(ContentCounter.item_id, func.sum(ContentCounter.impressions),
                             func.sum(ContentCounter.clicks)).where(ContentCounter.item_id.in_(ids))
                      .group_by(ContentCounter.item_id))
    return {i: (int(a or 0), int(b or 0)) for i, a, b in rows}


def _view(row: ContentItem, counts: tuple[int, int] = (0, 0)) -> dict[str, Any]:
    return {"id": row.id, "content_type": row.content_type, "slot": row.slot, "app": SLOTS[row.slot].app
            if row.slot in SLOTS else None, "title": row.title, "body": row.body, "image_url": row.image_url,
            "link_url": row.link_url, "pincodes": row.pincodes, "services": row.services,
            "start_at": _iso(row.start_at), "end_at": _iso(row.end_at), "priority": row.priority,
            "status": row.status, "created_by": row.created_by, "submitted_by": row.submitted_by,
            "submitted_at": _iso(row.submitted_at), "reviewed_by": row.reviewed_by,
            "reviewed_at": _iso(row.reviewed_at), "review_reason": row.review_reason,
            "deactivated_by": row.deactivated_by, "deactivated_at": _iso(row.deactivated_at),
            "deactivate_reason": row.deactivate_reason, "version": row.version,
            "impressions": counts[0], "clicks": counts[1], "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at)}


def _item(db: Session, item_id: str) -> ContentItem:
    row = db.get(ContentItem, item_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such content item.", "content_not_found")
    return row


def _cas(db: Session, row: ContentItem, now: datetime, expected: set[str], version: int | None = None,
         **values: Any) -> None:
    cond = [ContentItem.id == row.id, ContentItem.status.in_(expected),
            ContentItem.version == (row.version if version is None else version)]
    done = db.execute(update(ContentItem).where(*cond).values(**values, version=ContentItem.version + 1,
                                                                updated_at=now)).rowcount
    if done != 1:
        raise _refuse(ErrorCode.CONFLICT, "This content item changed; reload.", "state_changed")
    db.refresh(row)


@router.get("/content-slots")
def list_slots(actor: AnyStaff) -> dict[str, Any]:
    _need(_viewer(actor), "Marketing, social media, their heads, SA and AU see app content.")
    return {"items": [{"code": s.code, "app": s.app, "label": s.label, "max_items": s.max_items,
                       "types": list(s.types)} for s in SLOTS.values()]}


@router.post("/content-items", status_code=201)
def create_item(body: ItemBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _need(_author(actor), "Social media (SM) and Marketing (MK) write app content.")
    _check(body)
    row = ContentItem(id=f"ci-{uuid4().hex[:16]}", **body.model_dump(), status=S.DRAFT.value,
                      created_by=actor.subject, version=1, created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    _log(db, "content.created", actor, row.id, now, after={"slot": row.slot, "type": row.content_type})
    return _view(row)


@router.get("/content-items")
def list_items(actor: AnyStaff, db: DbSession, status: Literal[
        "draft", "in_review", "published", "rejected", "deactivated"] | None = None,
               slot: Annotated[str | None, Query(max_length=48)] = None) -> dict[str, Any]:
    _need(_viewer(actor), "Marketing, social media, their heads, SA and AU see app content.")
    query = select(ContentItem)
    if status is not None:
        query = query.where(ContentItem.status == status)
    if slot is not None:
        query = query.where(ContentItem.slot == slot)
    rows = list(db.scalars(query.order_by(ContentItem.updated_at.desc(), ContentItem.id).limit(500)))
    counts = _counts(db, [r.id for r in rows])
    return {"items": [_view(r, counts.get(r.id, (0, 0))) for r in rows]}


@router.patch("/content-items/{item_id}")
def edit_item(item_id: str, body: ItemPatch, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """A full replacement of the editable fields; a rejected item becomes a draft again. 409 `state_changed`."""
    _need(_author(actor), "Social media (SM) and Marketing (MK) write app content.")
    _check(body)
    row = _item(db, item_id)
    with _refusals_roll_back(db):
        _cas(db, row, now, {S.DRAFT.value, S.REJECTED.value}, version=body.version,
             **body.model_dump(exclude={"version"}), status=S.DRAFT.value, submitted_by=None, submitted_at=None,
             reviewed_by=None, reviewed_at=None, review_reason=None)
        _log(db, "content.edited", actor, row.id, now)
    return _view(row)


@router.post("/content-items/{item_id}/submit")
def submit_item(item_id: str, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _need(_author(actor), "Social media (SM) and Marketing (MK) submit app content.")
    row = _item(db, item_id)
    with _refusals_roll_back(db):
        _cas(db, row, now, {S.DRAFT.value}, status=S.IN_REVIEW.value, submitted_by=actor.subject, submitted_at=now)
        _log(db, "content.submitted", actor, row.id, now)
    return _view(row)


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason_code: ReasonCode | None = None


@router.post("/content-items/{item_id}/decision")
def decide_item(item_id: str, raw: Annotated[DecisionBody, Body()], actor: AnyStaff, db: DbSession,
                now: Now) -> dict[str, Any]:
    """The head of D13 or D8, never the author or the submitter (409 `separation_of_duties`). Reject needs a reason."""
    _need(_reviewer(actor), "Only the head of D13 or D8 publishes app content.")
    row = _item(db, item_id)
    if actor.subject in (row.created_by, row.submitted_by):
        raise _refuse(ErrorCode.CONFLICT, "The author never publishes their own content.", "separation_of_duties")
    if row.status != S.IN_REVIEW.value:
        raise _refuse(ErrorCode.CONFLICT, "This item is not waiting for review.", "already_decided")
    if raw.decision == "reject" and raw.reason_code is None:
        raise _refuse(ErrorCode.VALIDATION, "A rejection needs a reason code.", "reason_required")
    target = S.PUBLISHED.value if raw.decision == "approve" else S.REJECTED.value
    with _refusals_roll_back(db):
        _cas(db, row, now, {S.IN_REVIEW.value}, status=target, reviewed_by=actor.subject, reviewed_at=now,
             review_reason=raw.reason_code)
        _log(db, f"content.{target}", actor, row.id, now, reason_code=raw.reason_code)
    return _view(row)


class DeactivateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: ReasonCode


@router.post("/content-items/{item_id}/deactivate")
def deactivate_item(item_id: str, body: DeactivateBody, actor: AnyStaff, db: DbSession,
                    now: Now) -> dict[str, Any]:
    _need(_author(actor) or _reviewer(actor), "Marketing, social media or their heads take content down.")
    row = _item(db, item_id)
    with _refusals_roll_back(db):
        _cas(db, row, now, {S.PUBLISHED.value}, status=S.DEACTIVATED.value, deactivated_by=actor.subject,
             deactivated_at=now, deactivate_reason=body.reason_code)
        _log(db, "content.deactivated", actor, row.id, now, reason_code=body.reason_code)
    return _view(row)


# --- public reads and counters (no sign-in) ----------------------------------------------------------------------


def _live(row: ContentItem, now: datetime) -> bool:
    return row.status == S.PUBLISHED.value and _aware(row.start_at) <= now < _aware(row.end_at)


@public_router.get("/{slot}")
def app_content(slot: Annotated[str, Path(max_length=48)], db: DbSession, now: Now,
                pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None,
                service: Annotated[str | None, Query(max_length=100)] = None) -> dict[str, Any]:
    """`{slot, items[{id, content_type, title, body, image_url, link_url, end_at}]}`: live published items whose
    targeting matches (an item with pincodes or services is shown only when the app sends a matching one), highest
    priority first, at most the slot's `max_items`. 404 `slot_unknown`."""
    spec = SLOTS.get(slot)
    if spec is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such app slot.", "slot_unknown")
    wanted = (service or "").strip().lower() or None
    rows = db.scalars(select(ContentItem).where(ContentItem.slot == slot, ContentItem.status == S.PUBLISHED.value,
                                                ContentItem.start_at <= now, ContentItem.end_at > now)
                      .order_by(ContentItem.priority.desc(), ContentItem.start_at.desc(), ContentItem.id))
    out = []
    for row in rows:
        if row.pincodes and pincode not in row.pincodes:
            continue
        if row.services and wanted not in row.services:
            continue
        out.append({"id": row.id, "content_type": row.content_type, "title": row.title, "body": row.body,
                    "image_url": row.image_url, "link_url": row.link_url, "end_at": _iso(row.end_at)})
        if len(out) >= spec.max_items:
            break
    return {"slot": slot, "app": spec.app, "items": out}


class EventBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["impression", "click"]


@public_router.post("/{item_id}/events", status_code=202)
def content_event(item_id: Annotated[str, Path(max_length=40)], body: EventBody, db: DbSession,
                  now: Now) -> dict[str, Any]:
    """Counts one impression or click of a LIVE item (404 `content_not_found` otherwise). Nothing about the viewer is
    stored."""
    row = db.get(ContentItem, item_id)
    if row is None or not _live(row, now):
        raise _refuse(ErrorCode.NOT_FOUND, "No such live content item.", "content_not_found")
    day = now.astimezone(SCHEDULE_TIMEZONE).date()
    column = ContentCounter.impressions if body.type == "impression" else ContentCounter.clicks
    done = db.execute(update(ContentCounter).where(ContentCounter.item_id == row.id, ContentCounter.day == day)
                      .values({column: column + 1})).rowcount
    if not done:
        try:
            with db.begin_nested():
                db.add(ContentCounter(item_id=row.id, day=day, impressions=int(body.type == "impression"),
                                      clicks=int(body.type == "click")))
                db.flush()
        except IntegrityError:  # a concurrent first event of the day: count on the row it created
            db.execute(update(ContentCounter).where(ContentCounter.item_id == row.id, ContentCounter.day == day)
                       .values({column: column + 1}))
    return {"counted": True}
