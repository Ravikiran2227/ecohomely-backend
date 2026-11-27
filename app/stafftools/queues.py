"""Console list (B_console_coverage mock rows; DECISIONS T-136..): staff-realm queues. Mounted with a staff verifier.

    GET  /operations/stuck-board                              E-57  IO, OC, DH(D4), SA, AU (read)
    POST /operations/stuck-board/acknowledgements {key, note?} E-57  IO, OC, DH(D4), SA
    GET  /operations/reviews?state=&party=&max_stars=&limit=&offset=     QR, CS, DH(D10), AU   (CR-B5)
    POST /operations/reviews/{rating_id}/hide    {reason_code, note?}    QR, DH(D10)
    POST /operations/reviews/{rating_id}/restore {reason_code, note?}    QR, DH(D10)

The stuck board is the existing alert board (`app.alerts.router`) with the contract's E-57 roles (the legacy
`/operations/alert-board` accepts IO only); SOS alerts still need an SOS responder (H7). 404 `alerts_off` while
INSTANT_ALERT_ACKS_ENABLED is off. Reviews: `other` needs a note; a hidden review leaves the partner average; every
change is audited (`review.hidden`, `review.restored`); a repeat of the same state answers `changed: false`."""

from datetime import datetime
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import func, select

from app.alerts.router import AcknowledgeRequest
from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.ratings.models import JobRating
from app.ratings.moderation_models import ReviewModeration
from app.reconciliation.service import _aware
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/operations", tags=["operations"])
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def _roles(actor: StaffActor) -> tuple[str, ...]:
    return tuple(sorted(r.value for r in actor.roles))


def _scope(actor: StaffActor, roles: set[R], head: Department) -> None:
    if actor.roles & roles or acts_as_head_of(actor, head):
        return
    raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                   details={"reason": "department_scope", "department": head.value})


# --- E-57 stuck jobs and alerts -------------------------------------------------------------------------------------


def _board_on(request: Request) -> Any:
    settings = request.app.state.settings
    if not (settings.instant_operations_alerts_enabled and settings.instant_alert_acks_enabled):
        raise ApiError(ErrorCode.NOT_FOUND, "The alert board is off.", details={"reason": "alerts_off"})
    return settings


@router.get("/stuck-board")
def stuck_board(actor: Annotated[StaffActor, Depends(require_staff_role(R.IO, R.OC, R.DH, R.SA, R.AU))],
                request: Request, db: DbSession, now: Now) -> Any:
    from app.alerts.router import board

    _scope(actor, {R.IO, R.OC, R.SA, R.AU}, Department.D4)
    return board(db, now, _board_on(request))


@router.post("/stuck-board/acknowledgements", status_code=201)
def stuck_acknowledge(body: AcknowledgeRequest, request: Request, response: Response,
                      actor: Annotated[StaffActor, Depends(require_staff_role(R.IO, R.OC, R.DH, R.SA))],
                      db: DbSession, now: Now) -> Any:
    from app.alerts.router import acknowledge

    _scope(actor, {R.IO, R.OC, R.SA}, Department.D4)
    _board_on(request)
    item = acknowledge(body, request, response, SimpleNamespace(subject=actor.subject), db, now)
    if response.status_code != 200:  # the first acknowledgement only
        audit(db, kind="alert.acknowledged", actor=actor.subject, subject=item.key, now=now, roles=_roles(actor),
              department=Department.D4.value, after={"kind": item.kind, "note": body.note})
    return item


# --- CR-B5 review moderation ----------------------------------------------------------------------------------------


def moderation_of(db: Any, rating_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not rating_ids:
        return {}
    return {m.rating_id: {"moderation_state": m.state, "moderation_reason": m.reason_code, "moderated_by": m.actor,
                          "moderated_at": _aware(m.changed_at).isoformat()}
            for m in db.scalars(select(ReviewModeration).where(ReviewModeration.rating_id.in_(rating_ids)))}


def _review(r: JobRating, state: dict[str, Any] | None) -> dict[str, Any]:
    return {"rating_id": r.id, "job_id": r.job_id, "party": r.party, "stars": r.stars, "tags": r.tags or [],
            "comment": r.comment, "ratee_id": r.ratee_id, "created_at": _aware(r.created_at).isoformat(),
            **(state or {"moderation_state": "visible", "moderation_reason": None, "moderated_by": None,
                         "moderated_at": None})}


@router.get("/reviews")
def reviews(actor: Annotated[StaffActor, Depends(require_staff_role(R.QR, R.CS, R.DH, R.AU))], db: DbSession,
            state: Literal["visible", "hidden"] | None = None, party: Literal["customer", "partner"] | None = None,
            max_stars: Annotated[int | None, Query(ge=1, le=5)] = None,
            limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    _scope(actor, {R.QR, R.CS, R.AU}, Department.D10)
    hidden = select(ReviewModeration.rating_id).where(ReviewModeration.state == "hidden")
    query = select(JobRating)
    if state == "hidden":
        query = query.where(JobRating.id.in_(hidden))
    elif state == "visible":
        query = query.where(JobRating.id.not_in(hidden))
    if party is not None:
        query = query.where(JobRating.party == party)
    if max_stars is not None:
        query = query.where(JobRating.stars <= max_stars)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = list(db.scalars(query.order_by(JobRating.created_at.desc(), JobRating.id).limit(limit).offset(offset)))
    states = moderation_of(db, [r.id for r in page])
    return {"items": [_review(r, states.get(r.id)) for r in page], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


class ModerationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Code
    note: Note | None = None


Moderator = Annotated[StaffActor, Depends(require_staff_role(R.QR, R.DH))]


def _moderate(db: Any, actor: StaffActor, rating_id: str, body: ModerationBody, state: str,
              now: datetime) -> dict[str, Any]:
    _scope(actor, {R.QR}, Department.D10)
    if body.reason_code == "other" and not body.note:
        raise ApiError(ErrorCode.VALIDATION, "A note is required for `other`.", details={"reason": "note_required"})
    rating = db.get(JobRating, rating_id)
    if rating is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No such review.", details={"reason": "review_unknown"})
    row = db.get(ReviewModeration, rating_id)
    before = row.state if row is not None else "visible"
    if before == state:
        return {**_review(rating, moderation_of(db, [rating_id]).get(rating_id)), "changed": False}
    if row is None:
        db.add(ReviewModeration(rating_id=rating_id, state=state, reason_code=body.reason_code, note=body.note,
                                actor=actor.subject, changed_at=now))
    else:
        row.state, row.reason_code, row.note, row.actor, row.changed_at = (state, body.reason_code, body.note,
                                                                           actor.subject, now)
    audit(db, kind=f"review.{'hidden' if state == 'hidden' else 'restored'}", actor=actor.subject, subject=rating_id,
          now=now, roles=_roles(actor), department=Department.D10.value, reason_code=body.reason_code,
          before={"state": before}, after={"state": state, "note": body.note})
    db.flush()
    return {**_review(rating, moderation_of(db, [rating_id]).get(rating_id)), "changed": True}


@router.post("/reviews/{rating_id}/hide")
def hide(rating_id: str, body: ModerationBody, actor: Moderator, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        return _moderate(db, actor, rating_id, body, "hidden", now)


@router.post("/reviews/{rating_id}/restore")
def restore(rating_id: str, body: ModerationBody, actor: Moderator, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        return _moderate(db, actor, rating_id, body, "visible", now)
