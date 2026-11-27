"""T-B1: the per-pincode status workflow (`app/service_area/status.py`), one
test per rule of its docstring. SQLite, synthetic actors, no network.

Pincodes used (from the seeded owner list): 530002 is Regular live / Instant
pilot (Wave 1); 530057 is Regular live / Instant not served (Wave 2);
531173 is Instant promotion blocked (owner confirmation pending)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401
from app.alerts.escalation import MockAlertNotifier
from app.alerts.models import AlertEscalation
from app.core.errors import ApiError, ErrorCode
from app.db.base import Base
from app.db.session import Database
from app.service_area import status as svc
from app.service_area.status_models import (
    AreaStatus, ChangeKind, ChangeState, Product, ServiceAreaAuditEvent, ServiceAreaPincode, ServiceAreaStatusChange,
)
from app.service_area.table import load_service_area_table, seed_service_area_table

CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
T0 = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
WAVE1, WAVE2, BLOCKED = "530002", "530057", "531173"
REGULAR, INSTANT = Product.REGULAR, Product.INSTANT
LIVE, PILOT, WAITLIST, NOT_SERVED = AreaStatus.LIVE, AreaStatus.PILOT, AreaStatus.WAITLIST, AreaStatus.NOT_SERVED


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Session]:
    database = Database(f"sqlite:///{tmp_path / 'sa.db'}")
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session:
        seed_service_area_table(session, load_service_area_table(CSV), actor="seed-script", now=T0)
        session.commit()
        yield session
    database.dispose()


def reason_of(error: pytest.ExceptionInfo[ApiError]) -> str:
    return error.value.details["reason"]


def propose(db: Session, pincode: str = WAVE2, product: Product = INSTANT, to: AreaStatus = PILOT,
            by: str = "ops-a", at: datetime = T0) -> ServiceAreaStatusChange:
    return svc.propose_change(db, pincode, product, to, reason="demand", proposer=by, now=at)


def audit_types(db: Session, pincode: str) -> list[str]:
    return [e.event_type for e in svc.audit_trail(db, pincode)]


# --- rule 1: two independent statuses ----------------------------------------------------------------------------------


def test_each_pincode_has_independent_regular_and_instant_statuses(db: Session) -> None:
    assert (svc.status_of(db, WAVE1, REGULAR), svc.status_of(db, WAVE1, INSTANT)) == (LIVE, PILOT)
    assert (svc.status_of(db, WAVE2, REGULAR), svc.status_of(db, WAVE2, INSTANT)) == (LIVE, NOT_SERVED)
    change = propose(db, WAVE2, INSTANT, PILOT)
    svc.approve_change(db, change.id, approver="ops-b", now=T0)
    assert (svc.status_of(db, WAVE2, REGULAR), svc.status_of(db, WAVE2, INSTANT)) == (LIVE, PILOT)
    change = propose(db, WAVE2, REGULAR, WAITLIST)
    svc.approve_change(db, change.id, approver="ops-b", now=T0)
    assert (svc.status_of(db, WAVE2, REGULAR), svc.status_of(db, WAVE2, INSTANT)) == (WAITLIST, PILOT)


@pytest.mark.parametrize("status", list(AreaStatus))
def test_every_status_can_be_reached_by_a_change(db: Session, status: AreaStatus) -> None:
    current = svc.status_of(db, WAVE1, REGULAR)
    target = status if status is not current else PILOT
    change = propose(db, WAVE1, REGULAR, target)
    svc.approve_change(db, change.id, approver="ops-b", now=T0)
    assert svc.status_of(db, WAVE1, REGULAR) is target


def test_unknown_product_status_and_pincode_are_refused(db: Session) -> None:
    with pytest.raises(ApiError) as error:
        svc.propose_change(db, WAVE2, "both", PILOT, reason="r", proposer="a", now=T0)
    assert reason_of(error) == "unknown_product"
    with pytest.raises(ApiError) as error:
        svc.propose_change(db, WAVE2, INSTANT, "open", reason="r", proposer="a", now=T0)
    assert reason_of(error) == "unknown_status"
    with pytest.raises(ApiError) as error:
        svc.propose_change(db, "999999", INSTANT, PILOT, reason="r", proposer="a", now=T0)
    assert error.value.code is ErrorCode.NOT_FOUND and reason_of(error) == "pincode_unknown"


def test_a_pincode_outside_the_table_is_not_served_and_not_bookable(db: Session) -> None:
    assert svc.status_of(db, "999999", REGULAR) is NOT_SERVED
    assert not svc.is_bookable(db, "999999", INSTANT)


@pytest.mark.parametrize("status, bookable", [(LIVE, True), (PILOT, True), (WAITLIST, False), (NOT_SERVED, False)])
def test_live_and_pilot_are_bookable_waitlist_and_not_served_are_not(db: Session, status: AreaStatus,
                                                                      bookable: bool) -> None:
    db.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == WAVE1)
               .values(regular_status=status.value))
    assert svc.is_bookable(db, WAVE1, REGULAR) is bookable


# --- rule 2: proposer != approver ---------------------------------------------------------------------------------------


def test_proposing_changes_nothing_until_a_second_person_approves(db: Session) -> None:
    change = propose(db)
    assert change.state == ChangeState.PENDING.value
    assert svc.status_of(db, WAVE2, INSTANT) is NOT_SERVED
    svc.approve_change(db, change.id, approver="ops-b", now=T0 + timedelta(hours=1), note="ok")
    assert svc.status_of(db, WAVE2, INSTANT) is PILOT
    assert (change.state, change.decided_by, change.decision_note) == (ChangeState.APPROVED.value, "ops-b", "ok")


@pytest.mark.parametrize("approver", ["ops-a", "  ops-a  ", "OPS-A", "Ops-A "])
def test_the_proposer_cannot_approve_their_own_change(db: Session, approver: str) -> None:
    change = propose(db, by="ops-a")
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, change.id, approver=approver, now=T0)
    assert error.value.code is ErrorCode.FORBIDDEN and reason_of(error) == "same_person"
    assert svc.status_of(db, WAVE2, INSTANT) is NOT_SERVED and change.state == ChangeState.PENDING.value


@pytest.mark.parametrize("who", ["", "   ", None])
def test_a_blank_actor_is_refused(db: Session, who: str | None) -> None:
    with pytest.raises(ApiError) as error:
        propose(db, by=who)  # type: ignore[arg-type]
    assert reason_of(error) == "proposer_required"
    change = propose(db)
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, change.id, approver=who, now=T0)  # type: ignore[arg-type]
    assert reason_of(error) == "approver_required"


def test_a_decided_change_cannot_be_decided_again(db: Session) -> None:
    change = propose(db)
    svc.approve_change(db, change.id, approver="ops-b", now=T0)
    for call in (lambda: svc.approve_change(db, change.id, approver="ops-c", now=T0),
                 lambda: svc.reject_change(db, change.id, decider="ops-c", note="no", now=T0),
                 lambda: svc.withdraw_change(db, change.id, actor="ops-a", now=T0)):
        with pytest.raises(ApiError) as error:
            call()
        assert reason_of(error) == "change_not_pending"
    assert svc.status_of(db, WAVE2, INSTANT) is PILOT


def test_the_database_also_refuses_a_decider_equal_to_the_proposer(db: Session) -> None:
    change = propose(db)
    with pytest.raises(IntegrityError):
        db.execute(update(ServiceAreaStatusChange).where(ServiceAreaStatusChange.id == change.id)
                   .values(decided_by="ops-a"))
        db.flush()
    db.rollback()


# --- rule 3: reasons ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_proposing_suspending_and_rejecting_need_a_reason(db: Session, reason: str | None) -> None:
    with pytest.raises(ApiError) as error:
        svc.propose_change(db, WAVE2, INSTANT, PILOT, reason=reason, proposer="ops-a", now=T0)  # type: ignore[arg-type]
    assert reason_of(error) == "reason_required"
    with pytest.raises(ApiError) as error:
        svc.emergency_suspend(db, WAVE1, INSTANT, reason=reason, actor="ops-a", now=T0)  # type: ignore[arg-type]
    assert reason_of(error) == "reason_required"
    change = propose(db)
    with pytest.raises(ApiError) as error:
        svc.reject_change(db, change.id, decider="ops-b", note=reason, now=T0)  # type: ignore[arg-type]
    assert reason_of(error) == "note_required"
    assert svc.status_of(db, WAVE1, INSTANT) is PILOT and svc.status_of(db, WAVE2, INSTANT) is NOT_SERVED


def test_a_second_person_can_reject_and_the_status_stays(db: Session) -> None:
    change = propose(db)
    svc.reject_change(db, change.id, decider="ops-b", note="not ready", now=T0)
    assert change.state == ChangeState.REJECTED.value and svc.status_of(db, WAVE2, INSTANT) is NOT_SERVED
    with pytest.raises(ApiError) as error:  # the proposer never decides their own change, rejection included
        svc.reject_change(db, propose(db).id, decider="ops-a", note="x", now=T0)
    assert reason_of(error) == "same_person"


def test_a_change_to_the_current_status_is_refused(db: Session) -> None:
    with pytest.raises(ApiError) as error:
        propose(db, WAVE1, INSTANT, PILOT)
    assert reason_of(error) == "status_unchanged"


# --- rule 4: one open change per pincode and product ------------------------------------------------------------------


def test_only_one_open_change_per_pincode_and_product(db: Session) -> None:
    propose(db, WAVE2, INSTANT, PILOT)
    with pytest.raises(ApiError) as error:
        propose(db, WAVE2, INSTANT, LIVE, by="ops-c")
    assert error.value.code is ErrorCode.CONFLICT and reason_of(error) == "change_already_open"
    propose(db, WAVE2, REGULAR, WAITLIST)  # the other product is independent
    propose(db, WAVE1, INSTANT, LIVE)      # another pincode is independent


def test_the_database_enforces_one_open_change_too(db: Session) -> None:
    propose(db, WAVE2, INSTANT, PILOT)
    db.add(ServiceAreaStatusChange(pincode=WAVE2, product="instant", kind=ChangeKind.STATUS_CHANGE.value,
                                   state="pending", from_status="not_served", to_status="live", reason="r",
                                   proposed_by="x", proposed_at=T0))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_a_closed_change_frees_the_slot(db: Session) -> None:
    change = propose(db)
    svc.reject_change(db, change.id, decider="ops-b", note="no", now=T0)
    assert propose(db, to=LIVE, by="ops-c").state == ChangeState.PENDING.value


# --- rule 5: stale approvals ------------------------------------------------------------------------------------------


def test_an_approval_is_refused_when_the_status_changed_since_the_proposal(db: Session) -> None:
    change = propose(db, WAVE1, REGULAR, WAITLIST)
    db.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == WAVE1)
               .values(regular_status=NOT_SERVED.value))
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, change.id, approver="ops-b", now=T0)
    assert reason_of(error) == "status_changed_since_proposal"
    assert change.state == ChangeState.PENDING.value
    svc.reject_change(db, change.id, decider="ops-b", note="stale", now=T0)  # it can still be closed


# --- rule 6: withdrawal -------------------------------------------------------------------------------------------------


def test_only_the_proposer_can_withdraw_a_pending_change(db: Session) -> None:
    change = propose(db)
    with pytest.raises(ApiError) as error:
        svc.withdraw_change(db, change.id, actor="ops-b", now=T0)
    assert error.value.code is ErrorCode.FORBIDDEN and reason_of(error) == "not_the_proposer"
    svc.withdraw_change(db, change.id, actor=" OPS-A", now=T0)
    assert change.state == ChangeState.WITHDRAWN.value and svc.status_of(db, WAVE2, INSTANT) is NOT_SERVED
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, change.id, approver="ops-b", now=T0)
    assert reason_of(error) == "change_not_pending"


def test_an_unknown_change_is_not_found(db: Session) -> None:
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, 9999, approver="ops-b", now=T0)
    assert error.value.code is ErrorCode.NOT_FOUND


# --- rule 7: Instant promotion block ------------------------------------------------------------------------------------


@pytest.mark.parametrize("target", [PILOT, LIVE, WAITLIST])
def test_instant_promotion_of_a_blocked_pincode_is_refused(db: Session, target: AreaStatus) -> None:
    assert svc.status_of(db, BLOCKED, INSTANT) is NOT_SERVED
    with pytest.raises(ApiError) as error:
        propose(db, BLOCKED, INSTANT, target)
    assert error.value.code is ErrorCode.CONFLICT and reason_of(error) == "instant_promotion_blocked"


def test_the_block_never_affects_regular(db: Session) -> None:
    assert svc.status_of(db, BLOCKED, REGULAR) is LIVE
    change = propose(db, BLOCKED, REGULAR, PILOT)
    svc.approve_change(db, change.id, approver="ops-b", now=T0)
    assert svc.status_of(db, BLOCKED, REGULAR) is PILOT


def test_a_block_added_after_a_proposal_is_enforced_at_approval(db: Session) -> None:
    change = propose(db, WAVE2, INSTANT, PILOT)
    db.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == WAVE2)
               .values(instant_promotion_blocked=True))
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, change.id, approver="ops-b", now=T0)
    assert reason_of(error) == "instant_promotion_blocked" and svc.status_of(db, WAVE2, INSTANT) is NOT_SERVED


def test_the_block_is_lifted_only_by_a_recorded_owner_confirmation_and_two_people(db: Session) -> None:
    ref = "owner message 2026-11-20: 531173 Pendurthi confirmed"
    unblock = svc.propose_unblock_instant(db, BLOCKED, owner_confirmation_ref=f"  {ref}  ", reason="owner confirmed",
                                          proposer="ops-a", now=T0)
    assert unblock.kind == ChangeKind.UNBLOCK_INSTANT.value and unblock.owner_confirmation_ref == ref
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, unblock.id, approver="ops-a", now=T0)
    assert reason_of(error) == "same_person"
    with pytest.raises(ApiError):  # still blocked while the unblock is pending
        propose(db, BLOCKED, INSTANT, PILOT, by="ops-c")
    svc.approve_change(db, unblock.id, approver="ops-b", now=T0)
    row = db.get(ServiceAreaPincode, BLOCKED)
    assert row is not None and row.instant_promotion_blocked is False and row.instant_status == "not_served"
    promotion = propose(db, BLOCKED, INSTANT, PILOT)  # the promotion itself is a separate two-person change
    svc.approve_change(db, promotion.id, approver="ops-b", now=T0)
    assert svc.status_of(db, BLOCKED, INSTANT) is PILOT
    trail = svc.audit_trail(db, BLOCKED)
    proposed = next(e for e in trail if e.event_type == "proposed" and e.change_id == unblock.id)
    unblocked = [e for e in trail if e.event_type == "unblocked"]
    assert len(unblocked) == 1 and ref in (proposed.reason or "") and ref in (unblocked[0].reason or "")


@pytest.mark.parametrize("ref", ["", "   ", None])
def test_unblocking_without_a_recorded_owner_confirmation_is_refused(db: Session, ref: str | None) -> None:
    with pytest.raises(ApiError) as error:
        svc.propose_unblock_instant(db, BLOCKED, owner_confirmation_ref=ref, reason="r",  # type: ignore[arg-type]
                                    proposer="ops-a", now=T0)
    assert reason_of(error) == "owner_confirmation_ref_required"
    row = db.get(ServiceAreaPincode, BLOCKED)
    assert row is not None and row.instant_promotion_blocked is True


def test_the_database_requires_the_owner_confirmation_on_an_unblock(db: Session) -> None:
    db.add(ServiceAreaStatusChange(pincode=BLOCKED, product="instant", kind=ChangeKind.UNBLOCK_INSTANT.value,
                                   state="pending", from_status="not_served", to_status="not_served", reason="r",
                                   proposed_by="x", proposed_at=T0))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_unblocking_an_unblocked_pincode_is_refused(db: Session) -> None:
    with pytest.raises(ApiError) as error:
        svc.propose_unblock_instant(db, WAVE2, owner_confirmation_ref="ref", reason="r", proposer="ops-a", now=T0)
    assert reason_of(error) == "not_blocked"


@pytest.mark.parametrize("pincode", ["531173", "530011", "531019"])
@pytest.mark.parametrize("target", [PILOT, LIVE, WAITLIST])
def test_all_three_unconfirmed_pincodes_block_any_instant_move_out_of_not_served(db: Session, pincode: str,
                                                                                 target: AreaStatus) -> None:
    assert svc.status_of(db, pincode, INSTANT) is NOT_SERVED
    with pytest.raises(ApiError) as error:
        propose(db, pincode, INSTANT, target)
    assert reason_of(error) == "instant_promotion_blocked"


# --- rules 8-9: emergency suspension ------------------------------------------------------------------------------------


def test_one_person_suspends_at_once_and_the_previous_status_is_kept(db: Session) -> None:
    change = svc.emergency_suspend(db, WAVE1, INSTANT, reason="safety incident", actor="ops-a", now=T0)
    assert svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED and svc.status_of(db, WAVE1, REGULAR) is LIVE
    assert (change.state, change.from_status, change.kind) == (
        ChangeState.UNCONFIRMED.value, "pilot", ChangeKind.EMERGENCY_SUSPENSION.value)
    assert svc._aware(change.confirm_by) == T0 + timedelta(hours=24)  # type: ignore[arg-type]
    assert not svc.is_bookable(db, WAVE1, INSTANT)


def test_a_second_person_confirms_within_24_hours_and_the_suspension_stays(db: Session) -> None:
    change = svc.emergency_suspend(db, WAVE1, INSTANT, reason="safety incident", actor="ops-a", now=T0)
    svc.confirm_suspension(db, change.id, confirmer="ops-b", now=T0 + timedelta(hours=24), note="agreed")  # at the limit
    assert change.state == ChangeState.CONFIRMED.value and change.decided_by == "ops-b"
    assert svc.overdue_suspensions(db, T0 + timedelta(days=30)) == []
    assert svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED


@pytest.mark.parametrize("confirmer", ["ops-a", " OPS-A "])
def test_the_suspender_cannot_confirm_their_own_suspension(db: Session, confirmer: str) -> None:
    change = svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    with pytest.raises(ApiError) as error:
        svc.confirm_suspension(db, change.id, confirmer=confirmer, now=T0 + timedelta(hours=1))
    assert error.value.code is ErrorCode.FORBIDDEN and reason_of(error) == "same_person"
    assert change.state == ChangeState.UNCONFIRMED.value


def test_an_unconfirmed_suspension_is_never_restored_automatically(db: Session) -> None:
    change = svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    assert svc.overdue_suspensions(db, T0 + timedelta(hours=24)) == []  # the deadline itself is still on time
    assert svc.overdue_suspensions(db, T0 + timedelta(hours=24, seconds=1)) == [change]
    later = T0 + timedelta(days=30)
    assert svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED and change.state == ChangeState.UNCONFIRMED.value
    with pytest.raises(ApiError) as error:  # nothing can be proposed over it; returning needs confirm + two people
        propose(db, WAVE1, INSTANT, PILOT, by="ops-c", at=later)
    assert reason_of(error) == "change_already_open"
    assert audit_types(db, WAVE1)[-1] == "suspended"


def test_an_overdue_suspension_alerts_the_ops_head_and_super_admin_once(db: Session) -> None:
    change = svc.emergency_suspend(db, WAVE1, INSTANT, reason="safety incident", actor="ops-a", now=T0)
    notifier = MockAlertNotifier()
    people = ["ops-head", "super-admin"]
    assert svc.escalate_overdue_suspensions(db, notifier, people, T0 + timedelta(hours=24)) == []  # not overdue yet
    due = T0 + timedelta(hours=24, minutes=1)
    assert svc.escalate_overdue_suspensions(db, notifier, people, due) == [change.id]
    assert [r for r, _ in notifier.sent] == people and "530002" in notifier.sent[0][1]
    assert svc._aware(change.escalated_at) == due  # type: ignore[arg-type]
    assert change.state == ChangeState.UNCONFIRMED.value and svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED
    row = db.scalar(select(AlertEscalation))
    assert row is not None and row.kind == svc.ALERT_KIND and row.recipients == 2
    assert (row.channel, row.outcome) == ("mock", "simulated") and str(change.id) in row.alert_key
    last = svc.audit_trail(db, WAVE1)[-1]
    assert (last.event_type, last.actor_id, last.change_id) == ("suspension_escalated", svc.SYSTEM_ACTOR, change.id)
    assert svc.escalate_overdue_suspensions(db, notifier, people, due + timedelta(days=1)) == []  # once only
    assert len(notifier.sent) == 2 and len(list(db.scalars(select(AlertEscalation)))) == 1


@pytest.mark.parametrize("recipients", [[], ["", "  "]])
def test_an_overdue_alert_needs_a_recipient(db: Session, recipients: list[str]) -> None:
    svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    with pytest.raises(ValueError, match="at least one recipient"):
        svc.escalate_overdue_suspensions(db, MockAlertNotifier(), recipients, T0 + timedelta(days=2))


def test_a_failed_alert_is_retried_not_recorded(db: Session) -> None:
    change = svc.emergency_suspend(db, WAVE1, REGULAR, reason="r", actor="ops-a", now=T0)

    class Failing(MockAlertNotifier):
        def send(self, recipient: str, subject: str, body: str) -> bool:
            return False

    due = T0 + timedelta(hours=30)
    assert svc.escalate_overdue_suspensions(db, Failing(), ["ops-head"], due) == []
    assert change.escalated_at is None and db.scalar(select(AlertEscalation)) is None
    assert svc.escalate_overdue_suspensions(db, MockAlertNotifier(), ["ops-head"], due) == [change.id]


def test_a_confirmed_suspension_is_not_escalated_and_a_late_confirmation_is_accepted(db: Session) -> None:
    change = svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    other = svc.emergency_suspend(db, WAVE1, REGULAR, reason="r", actor="ops-a", now=T0)
    svc.confirm_suspension(db, other.id, confirmer="ops-b", now=T0 + timedelta(hours=1))
    due = T0 + timedelta(hours=30)
    assert svc.escalate_overdue_suspensions(db, MockAlertNotifier(), ["ops-head"], due) == [change.id]
    svc.confirm_suspension(db, change.id, confirmer="ops-b", now=due + timedelta(hours=1))  # late, still a second person
    assert change.state == ChangeState.CONFIRMED.value and svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED
    assert svc.overdue_suspensions(db, due + timedelta(days=9)) == []


def test_returning_an_overdue_suspension_to_its_previous_status_needs_two_people(db: Session) -> None:
    suspension = svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    late = T0 + timedelta(days=3)
    svc.confirm_suspension(db, suspension.id, confirmer="ops-b", now=late)
    back = propose(db, WAVE1, INSTANT, PILOT, by="ops-a", at=late)
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, back.id, approver="OPS-A", now=late)
    assert reason_of(error) == "same_person" and svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED
    svc.approve_change(db, back.id, approver="ops-c", now=late)
    assert svc.status_of(db, WAVE1, INSTANT) is PILOT


def test_only_a_suspension_can_be_confirmed(db: Session) -> None:
    change = propose(db)
    with pytest.raises(ApiError) as error:
        svc.confirm_suspension(db, change.id, confirmer="ops-b", now=T0)
    assert reason_of(error) == "not_a_suspension"
    suspension = svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    svc.confirm_suspension(db, suspension.id, confirmer="ops-b", now=T0)
    with pytest.raises(ApiError) as error:
        svc.confirm_suspension(db, suspension.id, confirmer="ops-c", now=T0)
    assert reason_of(error) == "change_not_unconfirmed"


def test_suspension_is_refused_when_already_not_served(db: Session) -> None:
    with pytest.raises(ApiError) as error:
        svc.emergency_suspend(db, WAVE2, INSTANT, reason="r", actor="ops-a", now=T0)
    assert reason_of(error) == "already_not_served"


def test_a_suspension_supersedes_a_pending_proposal_and_says_so(db: Session) -> None:
    proposal = propose(db, WAVE1, INSTANT, LIVE)
    svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-c", now=T0)
    assert proposal.state == ChangeState.WITHDRAWN.value and proposal.decision_note == "superseded by an emergency suspension"
    assert audit_types(db, WAVE1)[-3:] == ["proposed", "withdrawn", "suspended"]
    assert svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED


def test_nothing_else_can_be_proposed_while_a_suspension_awaits_confirmation(db: Session) -> None:
    svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    with pytest.raises(ApiError) as error:
        propose(db, WAVE1, INSTANT, PILOT, by="ops-c")
    assert reason_of(error) == "change_already_open"


def test_reactivating_a_confirmed_suspension_is_always_two_person(db: Session) -> None:
    suspension = svc.emergency_suspend(db, WAVE1, INSTANT, reason="r", actor="ops-a", now=T0)
    svc.confirm_suspension(db, suspension.id, confirmer="ops-b", now=T0)
    reactivation = propose(db, WAVE1, INSTANT, PILOT, by="ops-a")
    with pytest.raises(ApiError) as error:
        svc.approve_change(db, reactivation.id, approver="ops-a", now=T0)
    assert reason_of(error) == "same_person" and svc.status_of(db, WAVE1, INSTANT) is NOT_SERVED
    svc.approve_change(db, reactivation.id, approver="ops-c", now=T0)
    assert svc.status_of(db, WAVE1, INSTANT) is PILOT


def test_the_database_requires_a_deadline_on_a_suspension(db: Session) -> None:
    db.add(ServiceAreaStatusChange(pincode=WAVE1, product="instant", kind=ChangeKind.EMERGENCY_SUSPENSION.value,
                                   state="unconfirmed", from_status="pilot", to_status="not_served", reason="r",
                                   proposed_by="x", proposed_at=T0))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


# --- rule 10: audit -------------------------------------------------------------------------------------------------------


def test_every_step_is_audited_with_who_what_and_when(db: Session) -> None:
    change = propose(db, WAVE2, INSTANT, PILOT, by="ops-a", at=T0)
    svc.approve_change(db, change.id, approver="ops-b", now=T0 + timedelta(minutes=5), note="go")
    other = propose(db, WAVE2, REGULAR, WAITLIST, by="ops-a", at=T0 + timedelta(minutes=6))
    svc.reject_change(db, other.id, decider="ops-b", note="no", now=T0 + timedelta(minutes=7))
    third = propose(db, WAVE2, REGULAR, PILOT, by="ops-a", at=T0 + timedelta(minutes=8))
    svc.withdraw_change(db, third.id, actor="ops-a", now=T0 + timedelta(minutes=9))
    trail = svc.audit_trail(db, WAVE2)
    assert [e.event_type for e in trail] == ["seeded", "seeded", "proposed", "approved", "proposed", "rejected",
                                             "proposed", "withdrawn"]
    approved = trail[3]
    assert (approved.actor_id, approved.product, approved.from_status, approved.to_status, approved.change_id,
            approved.reason) == ("ops-b", "instant", "not_served", "pilot", change.id, "go")
    assert [e.actor_id for e in trail[2:]] == ["ops-a", "ops-b", "ops-a", "ops-b", "ops-a", "ops-a"]
    assert all(e.created_at is not None for e in trail)


def test_a_refused_action_leaves_no_status_change_and_no_decision_audit(db: Session) -> None:
    change = propose(db)
    before = len(svc.audit_trail(db, WAVE2))
    with pytest.raises(ApiError):
        svc.approve_change(db, change.id, approver="ops-a", now=T0)
    assert len(svc.audit_trail(db, WAVE2)) == before
    assert db.scalar(select(ServiceAreaStatusChange.state).where(ServiceAreaStatusChange.id == change.id)) == "pending"
