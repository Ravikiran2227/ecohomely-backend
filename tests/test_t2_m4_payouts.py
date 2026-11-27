"""T2-M4: earnings ledger (E-110, E-111), weekly payout close (E-113), two-person payout batches (E-114..E-116) and
finance reads (E-112, E-117). File-backed SQLite with the dev seed (workers w-1001, w-2002 and their jobs), seeded
completed jobs (T-M3's completion flow is Session T's), Firebase emulator staff tokens and dev worker tokens.

Week used: 2030-W02 = Monday 7 Jan 2030 00:00 IST to Sunday 13 Jan 23:59 IST (closes 13 Jan 18:29 UTC)."""

from argparse import Namespace
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

import app.db.models  # noqa: F401
from app.audit.models import StaffAuditEvent
from app.auth.dev_provider import DevTokenAuthProvider
from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR
from app.core.clock import get_now
from app.core.errors import ApiError
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.dev.seed import seed
from app.earnings import ledger
from app.earnings.fee_table import FEE_TABLE_VERSION
from app.earnings.models import EarningEntry
from app.jobs.completion_models import QualityIssue
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM, JobEventType, record_job_event
from app.jobs.models import Job
from app.main import create_app
from app.notifications.models import Notification
from app.payouts import ops, service
from app.payouts.models import PayoutLine
from app.staff.models import Department as D
from app.staff.models import StaffMember
from app.staff.models import StaffRole as R
from app.staff.service import assign_department, grant_role
from tests.conftest import VENDOR, EMPLOYEE, make_settings, production_settings
from tests.test_t2_staff_realm import EMULATOR, PROJECT, TENANT, bearer, client_for, reason, staff_token

API = "/api/v1"
BATCHES = f"{API}/operations/payout-batches"
LEDGER = f"{API}/operations/ledger"
HOLDS = f"{API}/operations/payout-holds"
WEEKS = f"{API}/operations/payout-weeks"
EARNINGS = f"{API}/worker/earnings"
PAYOUTS = f"{API}/worker/payouts"
W02, W03 = "2030-W02", "2030-W03"
TUESDAY = datetime(2030, 1, 8, 5, 0, tzinfo=UTC)  # 10:30 IST, in W02
AFTER_CLOSE = datetime(2030, 1, 13, 18, 30, tzinfo=UTC)  # Monday 14 Jan 2030 00:00 IST: W02 has closed
FEE = 25_000  # the PROVISIONAL test fee per Instant job

STAFF: dict[str, tuple[list[R], dict[D, bool]]] = {
    "fo1": ([R.FO], {}), "fo2": ([R.FO], {}), "fa1": ([R.FA], {}), "sa1": ([R.SA], {}), "fo-sa": ([R.FO, R.SA], {}),
    "dh-d7": ([R.DH], {D.D7: True}), "dh-d4": ([R.DH], {D.D4: True}), "au1": ([R.AU], {}), "cs1": ([R.CS], {}),
}


@pytest.fixture(autouse=True)
def _emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, EMULATOR)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'm4.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed(session, now=TUESDAY - timedelta(days=1))
        for uid, (roles, departments) in STAFF.items():
            member = StaffMember(id=f"stf-{uid}", entra_tenant_id=TENANT, entra_object_id=uid,
                                 display_name=f"Staff {uid}", active=True)
            session.add(member)
            session.flush()
            for role in roles:
                grant_role(session, member, role, "test")
            for department, head in departments.items():
                assign_department(session, member, department, head=head, granted_by="test")
    yield db
    db.dispose()


@pytest.fixture
def clock() -> list[datetime]:
    return [AFTER_CLOSE]


def payouts_app(database: Database, clock: list[datetime], **settings: object) -> Any:
    values: dict[str, object] = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROJECT,
                                 "firebase_auth_emulator_host": EMULATOR, "staff_department_scoping": "enforced",
                                 "instant_payouts_enabled": True, "payout_minimum_minor": 30_000, **settings}
    application = create_app(make_settings(**values), database=database, auth_provider=DevTokenAuthProvider())
    application.dependency_overrides[get_now] = lambda: clock[0]
    return application


@pytest.fixture
def api(database: Database, clock: list[datetime]) -> Iterator[TestClient]:
    with client_for(payouts_app(database, clock)) as test_client:
        yield test_client


def who(uid: str) -> dict[str, str]:
    return bearer(staff_token(uid))


def key(value: str, uid: str) -> dict[str, str]:
    return {**who(uid), "Idempotency-Key": f"test-{value}"}  # 8 to 128 visible characters


def complete(database: Database, job_id: str, worker_id: str, at: datetime, *, re_clean_of: str | None = None) -> None:
    """A seeded completion (Session T's flow lands in T-M3): status and the `completed` event, as the real
    transition writes them."""
    with database.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        assert job is not None
        job.assigned_worker_id, job.status = worker_id, JobStatus.COMPLETED.value
        if re_clean_of is not None:  # a follow-up re-clean is linked to the original job and its quality issue
            session.add(QualityIssue(id=f"qi-{job_id}", job_id=re_clean_of, issue_type="re_clean_required",
                                     status="open", description="test"))
            session.flush()
            job.re_clean_of_job_id, job.re_clean_issue_id = re_clean_of, f"qi-{job_id}"
        session.flush()
        record_job_event(session, job_id=job_id, event_type=JobEventType.QUALITY_PASSED, actor=SYSTEM, now=at,
                         from_status=JobStatus.QUALITY_REVIEW, to_status=JobStatus.COMPLETED)


def entries(database: Database) -> list[EarningEntry]:
    with database.session_factory() as session:
        return list(session.scalars(select(EarningEntry).order_by(EarningEntry.id)))


def lines(database: Database) -> dict[tuple[str, str], PayoutLine]:
    with database.session_factory() as session:
        return {(l.week, l.worker_id): l for l in session.scalars(select(PayoutLine))}


def close(database: Database, week: str | None, now: datetime, minimum: int = 30_000) -> Any:
    with database.session_factory() as session, session.begin():
        if week is None:
            return service.close_ended_weeks(session, now=now, minimum_minor=minimum, closed_by="system:test")
        return service.close_week(session, week=week, now=now, minimum_minor=minimum, closed_by="system:test")


def hold(database: Database, worker_id: str, now: datetime, hours: int = 24) -> None:
    """A running hold, placed the only way there is (REVIEW_S1 H2): an FO proposes, a different FA approves."""
    with database.session_factory() as session, session.begin():
        row = service.propose_hold(session, worker_id=worker_id, reason="bank_changed", note=None, actor="stf-fo1",
                                   roles=frozenset({"fo"}), now=now)
        service.decide_hold(session, ref=service.hold_item(row)["id"], approve=True, reason_code=None, actor="stf-fa1",
                            roles=frozenset({"fa"}), now=now, hours=hours)


def standard_week(database: Database) -> None:
    """W02: w-1001 completes two jobs (Rs 500, payable at the Rs 300 test minimum), w-2002 one (Rs 250, carried)."""
    complete(database, "job-1001", "w-1001", TUESDAY)
    complete(database, "job-1003", "w-1001", TUESDAY + timedelta(hours=2))
    complete(database, "job-1002", "w-2002", TUESDAY + timedelta(hours=3))


def audit_kinds(database: Database) -> list[str]:
    with database.session_factory() as session:
        return list(session.scalars(select(StaffAuditEvent.kind).order_by(StaffAuditEvent.id)))


# --- weeks -----------------------------------------------------------------------------------------------------------

def test_ist_payout_weeks() -> None:
    assert ledger.week_of(datetime(2030, 1, 6, 18, 29, tzinfo=UTC)) == "2030-W01"  # Sunday 23:59 IST
    assert ledger.week_of(datetime(2030, 1, 6, 18, 30, tzinfo=UTC)) == W02  # Monday 00:00 IST
    assert ledger.close_time(W02) == datetime(2030, 1, 13, 18, 29, tzinfo=UTC)
    assert ledger.next_week("2026-W53") == "2027-W01" and ledger.previous_week(W02) == "2030-W01"
    for bad in ("2030-W54", "2030-02", "2027-W53", ""):
        with pytest.raises(ValueError):
            ledger.parse_week(bad)


# --- E-110: the ledger credit ----------------------------------------------------------------------------------------

def test_a_completed_job_credits_its_partner_once_at_the_fee_table(database: Database) -> None:
    standard_week(database)
    found = entries(database)
    assert [(e.job_id, e.worker_id, e.fee_minor, e.week) for e in found] == [
        ("job-1001", "w-1001", FEE, W02), ("job-1003", "w-1001", FEE, W02), ("job-1002", "w-2002", FEE, W02)]
    assert {(e.kind, e.fee_table_version, e.fee_status, e.model, e.currency) for e in found} == {
        ("job_fee", FEE_TABLE_VERSION, "provisional", "instant", "INR")}
    complete(database, "job-1001", "w-1001", TUESDAY + timedelta(days=1))  # a second completed event: no 2nd credit
    assert len(entries(database)) == 3


def test_no_credit_for_a_re_clean_or_a_job_without_a_partner(database: Database) -> None:
    complete(database, "job-1001", "w-1001", TUESDAY)
    complete(database, "job-1003", "w-1001", TUESDAY, re_clean_of="job-1001")  # follow-up re-clean (OPEN-T2-9)
    with database.session_factory() as session, session.begin():
        assert ledger.credit_job(session.connection(), "job-unknown", earned_at=TUESDAY, now=TUESDAY) is False
    assert [e.job_id for e in entries(database)] == ["job-1001"]


def test_a_failed_completion_leaves_no_credit(database: Database) -> None:
    with pytest.raises(RuntimeError), database.session_factory() as session, session.begin():
        job = session.get(Job, "job-1001")
        assert job is not None
        job.status = JobStatus.COMPLETED.value
        record_job_event(session, job_id="job-1001", event_type=JobEventType.QUALITY_PASSED, actor=SYSTEM,
                         now=TUESDAY, from_status=JobStatus.QUALITY_REVIEW, to_status=JobStatus.COMPLETED)
        raise RuntimeError("the completion fails after the event")
    assert entries(database) == []


def test_a_completion_in_a_closed_week_goes_to_the_next_open_week(database: Database) -> None:
    complete(database, "job-1001", "w-1001", TUESDAY)
    close(database, W02, AFTER_CLOSE)
    complete(database, "job-1003", "w-1001", TUESDAY + timedelta(days=4))  # completed in W02, recorded late
    assert [e.week for e in entries(database)] == [W02, W03]


def test_seeded_completed_jobs_are_credited_by_the_backfill(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        for job_id in ("job-1002", "job-1004"):  # completed without an event (seeded data)
            job = session.get(Job, job_id)
            assert job is not None
            job.status = JobStatus.COMPLETED.value
    with database.session_factory() as session, session.begin():
        assert ledger.credit_completed_jobs(session, now=AFTER_CLOSE) == 2
    with database.session_factory() as session, session.begin():
        assert ledger.credit_completed_jobs(session, now=AFTER_CLOSE) == 0  # idempotent
    assert sorted(e.job_id for e in entries(database)) == ["job-1002", "job-1004"]


# --- E-113: the week close ---------------------------------------------------------------------------------------------

def test_the_week_closes_on_sunday_2359_ist_with_minimum_and_carry_forward(database: Database) -> None:
    standard_week(database)
    with pytest.raises(ApiError) as refused:
        close(database, W02, AFTER_CLOSE - timedelta(minutes=2))
    assert refused.value.details["reason"] == "week_not_ended"
    summary = close(database, W02, AFTER_CLOSE)
    assert summary["payable"] == 1 and summary["carried"] == 1 and summary["payable_minor"] == 2 * FEE
    found = lines(database)
    assert (found[(W02, "w-1001")].state, found[(W02, "w-1001")].amount_minor) == ("payable", 2 * FEE)
    assert (found[(W02, "w-2002")].state, found[(W02, "w-2002")].carry_forward_minor) == ("carried", FEE)
    with pytest.raises(ApiError) as again:
        close(database, W02, AFTER_CLOSE)
    assert again.value.details["reason"] == "week_closed"

    complete(database, "job-1004", "w-2002", TUESDAY + timedelta(days=7))  # W03: Rs 250 + Rs 250 carried
    close(database, W03, AFTER_CLOSE + timedelta(days=7))
    found = lines(database)
    assert found[(W02, "w-2002")].carried_to_week == W03
    w03 = found[(W03, "w-2002")]
    assert (w03.state, w03.earned_minor, w03.carried_in_minor, w03.amount_minor) == ("payable", FEE, FEE, 2 * FEE)
    assert "payout.week_closed" in audit_kinds(database)


def test_weeks_close_in_order(database: Database) -> None:
    complete(database, "job-1001", "w-1001", TUESDAY)
    complete(database, "job-1003", "w-1001", TUESDAY + timedelta(days=7))
    with pytest.raises(ApiError) as refused:
        close(database, W03, AFTER_CLOSE + timedelta(days=7))
    assert refused.value.details == {"reason": "earlier_week_open", "weeks": [W02]}
    assert [s["week"] for s in close(database, None, AFTER_CLOSE + timedelta(days=7))] == [W02, W03]


def test_a_running_hold_carries_the_week_forward(database: Database) -> None:
    standard_week(database)
    hold(database, "w-1001", AFTER_CLOSE - timedelta(hours=1))
    close(database, W02, AFTER_CLOSE)
    line = lines(database)[(W02, "w-1001")]
    assert (line.state, line.amount_minor, line.carry_forward_minor) == ("held", 0, 2 * FEE)


# --- E-114..E-116: the two-person batch --------------------------------------------------------------------------------

def test_the_batch_flow_fo_proposes_fa_approves_fo_pays(api: TestClient, database: Database,
                                                        clock: list[datetime]) -> None:
    standard_week(database)
    assert reason(api.post(BATCHES, json={"week": W02}, headers=key("k-propose-1", "fo1"))) == "week_not_closed"
    close(database, W02, AFTER_CLOSE)
    proposed = api.post(BATCHES, json={"week": W02, "reason_code": "weekly_run"}, headers=key("k-propose-1", "fo1"))
    assert proposed.status_code == 201, proposed.text
    item = proposed.json()
    assert (item["kind"], item["status"], item["amount_minor"], item["line_count"]) == ("payout_batch", "pending",
                                                                                         2 * FEE, 1)
    assert [line["worker_id"] for line in item["lines"]] == ["w-1001"]  # w-2002 is carried, not in the batch
    replay = api.post(BATCHES, json={"week": W02, "reason_code": "weekly_run"}, headers=key("k-propose-1", "fo1"))
    assert replay.status_code == 200 and replay.json()["id"] == item["id"]
    assert reason(api.post(BATCHES, json={"week": W02}, headers=key("k-propose-2", "fo2"))) == "batch_exists"

    decision = f"{BATCHES}/{item['id']}/decision"
    assert reason(api.post(decision, json={"decision": "approve"}, headers=who("fo2"))) == "role_required"
    assert reason(api.post(decision, json={"decision": "reject"}, headers=who("fa1"))) == "note_required"
    approved = api.post(decision, json={"decision": "approve", "reason_code": "checked"}, headers=who("fa1"))
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert reason(api.post(decision, json={"decision": "approve"}, headers=who("sa1"))) == "already_decided"

    transfers = f"{BATCHES}/{item['id']}/transfers"
    assert reason(api.post(transfers, json={"lines": [{"worker_id": "w-2002", "transfer_reference": "MOCKTRF-1"}]},
                           headers=key("k-pay-1", "fo2"))) == "lines_mismatch"
    assert reason(api.post(transfers, json={"lines": [{"worker_id": "w-1001", "transfer_reference": "UTR123"}]},
                           headers=key("k-pay-2", "fo2"))) == "reference_invalid"
    hold(database, "w-1001", AFTER_CLOSE)
    body = {"lines": [{"worker_id": "w-1001", "transfer_reference": "MOCKTRF-2030-W02-1"}]}
    held = api.post(transfers, json=body, headers=key("k-pay-3", "fo2"))
    assert reason(held) == "hold_active" and held.json()["error"]["details"]["worker_ids"] == ["w-1001"]
    clock[0] = AFTER_CLOSE + timedelta(hours=25)  # the hold ran out (Wednesday is payout day)
    paid = api.post(transfers, json=body, headers=key("k-pay-4", "fo2"))
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "paid" and paid.json()["lines"][0]["transfer_reference"] == "MOCKTRF-2030-W02-1"
    assert reason(api.post(transfers, json=body, headers=key("k-pay-5", "fo2"))) == "already_paid"

    mine = api.get(PAYOUTS, headers=VENDOR).json()["items"]
    assert mine == [{"week": W02, "amount_minor": 2 * FEE, "carry_forward_minor": 0, "currency": "INR",
                     "status": "paid", "paid_on": "2030-01-15", "reference_last4": "02-1"}]  # IST date
    week = api.get(EARNINGS, params={"week": W02}, headers=VENDOR).json()
    assert (week["status"], week["total_minor"], len(week["entries"]), week["fee_status"]) == ("paid", 2 * FEE, 2,
                                                                                               "provisional")
    other = api.get(PAYOUTS, headers=EMPLOYEE).json()["items"]
    assert [(i["status"], i["carry_forward_minor"]) for i in other] == [("carried", FEE)]
    kinds = audit_kinds(database)
    for expected in ("payout_batch.proposed", "approval.decided", "payout_batch.approved", "payout_batch.paid"):
        assert expected in kinds
    with database.session_factory() as session:
        pushes = session.scalars(select(Notification).where(Notification.category == "payout_paid")).all()
    assert [(n.recipient_type, n.recipient_id, n.channel) for n in pushes] == [("worker", "w-1001", "push")]
    assert "500" not in pushes[0].body and "25000" not in pushes[0].body  # no amount in the text


def test_the_proposer_never_decides_and_a_rejection_frees_the_lines(api: TestClient, database: Database) -> None:
    standard_week(database)
    close(database, W02, AFTER_CLOSE)
    item = api.post(BATCHES, json={"week": W02}, headers=key("k-own-1", "fo-sa")).json()
    decision = f"{BATCHES}/{item['id']}/decision"
    assert reason(api.post(decision, json={"decision": "approve"}, headers=who("fo-sa"))) == "separation_of_duties"
    rejected = api.post(decision, json={"decision": "reject", "reason_code": "wrong_total"}, headers=who("sa1"))
    assert rejected.json()["status"] == "rejected" and rejected.json()["lines"] == []
    again = api.post(BATCHES, json={"week": W02}, headers=key("k-own-2", "fo1"))
    assert again.status_code == 201 and again.json()["line_count"] == 1


def test_a_hold_refuses_the_proposal_and_nothing_payable_is_refused(api: TestClient, database: Database) -> None:
    complete(database, "job-1002", "w-2002", TUESDAY)  # Rs 250 only: carried
    close(database, W02, AFTER_CLOSE)
    assert reason(api.post(BATCHES, json={"week": W02}, headers=key("k-np-1", "fo1"))) == "nothing_payable"
    complete(database, "job-1001", "w-1001", TUESDAY + timedelta(days=7))
    complete(database, "job-1003", "w-1001", TUESDAY + timedelta(days=7))
    close(database, W03, AFTER_CLOSE + timedelta(days=7))
    hold(database, "w-1001", AFTER_CLOSE)
    assert reason(api.post(BATCHES, json={"week": W03}, headers=key("k-np-2", "fo1"))) == "hold_active"
    assert reason(api.post(BATCHES, json={"week": "2030-W99"}, headers=key("k-np-3", "fo1"))) == "week_invalid"


# --- E-111, E-112, E-117 reads ---------------------------------------------------------------------------------------

def test_a_partner_sees_only_their_own_week(api: TestClient, database: Database, clock: list[datetime]) -> None:
    standard_week(database)
    clock[0] = TUESDAY + timedelta(days=1)
    week = api.get(EARNINGS, headers=VENDOR).json()  # default: this week (IST)
    assert (week["week"], week["status"], week["total_minor"]) == (W02, "open", 2 * FEE)
    assert {e["job_id"] for e in week["entries"]} == {"job-1001", "job-1003"} and "worker_id" not in week["entries"][0]
    assert {e["package_name"] for e in week["entries"]} == {"Deep Home Cleaning", "Split AC Deep Service (1 Unit)"}
    assert api.get(EARNINGS, headers=EMPLOYEE).json()["total_minor"] == FEE
    assert api.get(EARNINGS, params={"week": "2030-W99"}, headers=VENDOR).status_code == 422
    assert api.get(EARNINGS).status_code == 401


@pytest.mark.parametrize(("uid", "allowed"), [("fo1", True), ("fa1", True), ("sa1", True), ("au1", True),
                                              ("dh-d7", True), ("dh-d4", False), ("cs1", False)])
def test_finance_reads_by_role(api: TestClient, database: Database, uid: str, allowed: bool) -> None:
    standard_week(database)
    for path in (LEDGER, BATCHES, WEEKS):
        response = api.get(path, headers=who(uid))
        assert (response.status_code == 200) is allowed, (path, response.text)
    if uid == "dh-d4":
        assert reason(api.get(LEDGER, headers=who(uid))) == "department_scope"
    if allowed:
        found = api.get(LEDGER, params={"worker_id": "w-1001", "week": W02}, headers=who(uid)).json()
        assert (found["total"], found["total_minor"]) == (2, 2 * FEE)
        assert {i["name_masked"] for i in found["items"]} == {"Ravi K."}  # CR-B-S2-5 (Session T)


def test_the_staff_week_read_shows_open_and_closed_weeks_with_their_batch(
        api: TestClient, database: Database, clock: list[datetime]) -> None:
    """CR-B31: the console reads which weeks are open or closed (and their batch) instead of deriving it."""
    complete(database, "job-1001", "w-1001", TUESDAY)
    complete(database, "job-1003", "w-1001", TUESDAY + timedelta(hours=2))  # W02: Rs 500, payable
    complete(database, "job-1002", "w-2002", TUESDAY + timedelta(days=7))  # W03 has an entry and is still open
    close(database, W02, AFTER_CLOSE)
    batch = api.post(BATCHES, json={"week": W02}, headers=key("k-weeks-1", "fo1")).json()
    clock[0] = AFTER_CLOSE + timedelta(days=1)
    listed = api.get(WEEKS, headers=who("fa1"))
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert (body["total"], body["has_more"]) == (2, False)
    open_week, closed_week = body["items"]  # newest first
    assert (open_week["week"], open_week["status"], open_week["ended"], open_week["batch"]) == (W03, "open", False,
                                                                                                 None)
    assert open_week["closed_at"] is None  # Sunday 20 Jan 2030 23:59 IST
    assert datetime.fromisoformat(open_week["closes_at"]) == datetime(2030, 1, 20, 18, 29, tzinfo=UTC)
    assert (closed_week["week"], closed_week["status"], closed_week["ended"]) == (W02, "closed", True)
    assert (closed_week["closed_by"], closed_week["minimum_minor"]) == ("system:test", 30_000)
    assert closed_week["batch"] == {"id": batch["id"], "status": "pending"}
    assert api.get(WEEKS, params={"limit": 1, "offset": 1}, headers=who("au1")).json()["items"][0]["week"] == W02


def test_staff_cannot_use_the_partner_routes_and_partners_cannot_use_finance(api: TestClient) -> None:
    assert api.get(LEDGER, headers=VENDOR).status_code in (401, 403)
    assert api.post(BATCHES, json={"week": W02}, headers={**VENDOR, "Idempotency-Key": "test-k-partner-1"}).status_code \
        in (401, 403)


# --- configuration and the route table ----------------------------------------------------------------------------------

def test_production_refuses_payouts_at_provisional_fees(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)
    with pytest.raises(ValidationError, match="PROVISIONAL test fees"):
        production_settings(instant_payouts_enabled=True)
    assert production_settings().instant_payouts_enabled is False


def test_the_routes_exist_only_with_payouts_enabled(database: Database, clock: list[datetime]) -> None:
    with client_for(payouts_app(database, clock, instant_payouts_enabled=False)) as off:
        assert off.get(EARNINGS, headers=VENDOR).status_code == 404
        assert off.get(LEDGER, headers=who("fo1")).status_code == 404
    paths = set(payouts_app(database, clock).openapi()["paths"])
    money = {p for p in paths if "payout" in p or "earning" in p or "ledger" in p}
    assert money == {f"{API}/worker/earnings", f"{API}/worker/payouts", BATCHES, f"{BATCHES}/{{item}}",
                     f"{BATCHES}/{{item}}/decision", f"{BATCHES}/{{item}}/transfers", LEDGER, HOLDS,
                     f"{HOLDS}/{{item}}", f"{HOLDS}/{{item}}/decision", WEEKS}


def test_a_hold_is_proposed_by_fo_and_placed_only_when_fa_approves(api: TestClient, database: Database) -> None:
    """Handover 10I: FO proposes, a different FA approves; the hold then blocks the week's batch (24 h test value)."""
    body = {"worker_id": "w-1001", "reason": "bank_changed", "note": "bank account changed"}
    assert api.post(HOLDS, json=body, headers=key("hold-1", "fa1")).status_code == 403  # FA cannot propose
    created = api.post(HOLDS, json=body, headers=key("hold-1", "fo1"))
    assert created.status_code == 201 and created.json()["status"] == "pending"
    item = created.json()["id"]
    assert api.post(HOLDS, json=body, headers=key("hold-1", "fo1")).json()["id"] == item  # idempotent replay
    assert reason(api.post(HOLDS, json={**body, "reason": "other"}, headers=key("hold-2", "fo2"))) == "hold_pending"
    with database.session_factory() as session:
        assert service.held_workers(session, ["w-1001"], AFTER_CLOSE) == []  # nothing held while only proposed
    for uid in ("fo2", "sa1", "dh-d7"):  # only FA decides holds
        assert api.post(f"{HOLDS}/{item}/decision", json={"decision": "approve"}, headers=who(uid)).status_code == 403
    assert reason(api.post(f"{HOLDS}/{item}/decision", json={"decision": "reject"}, headers=who("fa1"))) == \
        "note_required"
    approved = api.post(f"{HOLDS}/{item}/decision", json={"decision": "approve"}, headers=who("fa1"))
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert approved.json()["hold_until"].startswith("2030-01-14T18:30")  # AFTER_CLOSE + 24 h
    assert reason(api.post(f"{HOLDS}/{item}/decision", json={"decision": "approve"}, headers=who("fa1"))) == \
        "already_decided"
    with database.session_factory() as session:
        assert service.held_workers(session, ["w-1001"], AFTER_CLOSE) == ["w-1001"]
    listed = api.get(HOLDS, params={"status": "approved"}, headers=who("au1")).json()
    assert [i["id"] for i in listed["items"]] == [item]
    assert {"payout.hold_proposed", "payout.hold_placed", "payout.hold_decided"} <= set(audit_kinds(database))


def test_the_proposer_never_decides_a_hold(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        row = service.propose_hold(session, worker_id="w-1001", reason="other", note=None, actor="stf-x",
                                   roles=frozenset({"fo"}), now=AFTER_CLOSE)
        ref = service.hold_item(row)["id"]
    with database.session_factory() as session, session.begin(), pytest.raises(ApiError) as refused:
        service.decide_hold(session, ref=ref, approve=True, reason_code=None, actor="stf-x",
                            roles=frozenset({"fo", "fa"}), now=AFTER_CLOSE, hours=24)  # even holding FA as well
    assert refused.value.details["reason"] == "separation_of_duties"


def test_the_ops_command(database: Database) -> None:
    standard_week(database)
    settings = make_settings(instant_payouts_enabled=True, payout_minimum_minor=30_000, payout_hold_hours=24)
    code, report = ops.run(database, settings, "close-week", Namespace(week=None, by=None), clock=lambda: AFTER_CLOSE)
    assert code == ops.EXIT_OK and report[0]["week"] == W02 and report[0]["payable"] == 1
    code, report = ops.run(database, settings, "close-week", Namespace(week=W02, by="ops1"), clock=lambda: AFTER_CLOSE)
    assert code == ops.EXIT_REFUSED and report["refused"]["reason"] == "week_closed"
    for command in ("propose-hold", "place-hold"):  # REVIEW_S1 H2: no CLI hold path at all (staff routes only)
        with pytest.raises(SystemExit):
            ops.main([command, "--worker", "w-1001", "--reason", "other", "--by", "ops1"])
        with pytest.raises(ValueError):
            ops.run(database, settings, command, Namespace(worker="w-1001", reason="other", by="ops1"),
                    clock=lambda: AFTER_CLOSE)
    code, report = ops.run(database, settings, "credit-completed", Namespace(), clock=lambda: AFTER_CLOSE)
    assert (code, report) == (ops.EXIT_OK, {"credited": 0})


def test_the_scheduler_task_closes_only_ended_weeks(database: Database) -> None:
    standard_week(database)
    settings = make_settings(instant_payouts_enabled=True, payout_minimum_minor=30_000)
    code, report = ops.scheduler_close_weeks(database, settings, clock=lambda: AFTER_CLOSE - timedelta(minutes=2))
    assert (code, report) == (ops.EXIT_OK, {"command": "payout-close-week", "result": []})  # Sunday 23:58 IST
    code, report = ops.scheduler_close_weeks(database, settings, clock=lambda: AFTER_CLOSE)
    assert code == ops.EXIT_OK and [w["week"] for w in report["result"]] == [W02]
    code, report = ops.scheduler_close_weeks(database, settings, clock=lambda: AFTER_CLOSE + timedelta(minutes=1))
    assert (code, report["result"]) == (ops.EXIT_OK, [])  # never twice


def test_the_ops_command_needs_payouts_enabled(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    from app.core import config

    monkeypatch.setattr(config, "get_settings", lambda: make_settings(instant_payouts_enabled=False))
    assert ops.main(["credit-completed"]) == ops.EXIT_DISABLED
    assert "INSTANT_PAYOUTS_ENABLED" in capsys.readouterr().out
