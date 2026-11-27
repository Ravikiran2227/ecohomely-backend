"""S1-T2 (FINAL_BUILD_PACK 3.1 item 2; PROPOSED contract R1 section 1): scheduled bookings end to end.

Booking rules (4 h notice, 30-day horizon, a time is required), the hold at validation and the `scheduled_release` task
(24 h before the start), the scheduled no-partner cancel (60 min before the start, full refund; never the ASAP 15-minute
rule, and a re-dispatch never extends it), the partner schedule conflict (60-minute buffer, at accept and in dispatch),
`booking_timing` in the customer responses (absent for ASAP) and the staff list E-140 at `/operations/scheduled-jobs`.
SQLite, synthetic data, mock payment provider, no network."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.cancellations import no_partner
from app.core.clock import get_now
from app.core.errors import ApiError
from app.customers.service import release_due_scheduled_jobs
from app.db.session import Database
from app.dispatch.service import DispatchService, ExclusionReason
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.service import SCHEDULE_CONFLICT_BUFFER, conflict_buffer, require_schedule_covers, schedule_conflicts
from app.payments.models import Payment, Refund
from app.payments.provider import MockPaymentProvider
from app.scheduler import runner
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.conftest import bearer, make_settings, schedule_every_day
from tests.production_auth import TENANT, create_production_app, entra_token
from tests.test_instant_batch_a import (  # noqa: F401 - fixtures and helpers of the Cycle 2 booking tests
    ADVANCE, ALL_ON, CUSTOMER, JOBS, NOW, OPS, PACKAGE, WORKER, Clock, _book, _client, _customers, _events, _job, _real_transactions,
    _rows, _set, _verify, clock, on,
)

API = "/api/v1"
OPS_JOBS = f"{API}/dev/operations/jobs"
TERRITORY = "terr-s1t2"
SOON = datetime(2030, 1, 2, 4, 30, tzinfo=UTC)  # 22.5 h after NOW: inside the 24 h release window
LATER = datetime(2030, 1, 3, 4, 30, tzinfo=UTC)  # 46.5 h after NOW: held until 24 h before
RELEASE = timedelta(hours=24)


@pytest.fixture
def sched(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:
    yield from _client(seeded_database, clock, **ALL_ON, instant_scheduled_booking_enabled=True)


def body(at: datetime | None, timing: str = "scheduled") -> dict[str, Any]:
    out = {**PACKAGE, "timing": timing}
    if at is None:
        out.pop("scheduled_at")
    else:
        out["scheduled_at"] = at.isoformat()
    return out


def kind(response: Any) -> str | None:
    details = response.json()["error"]["details"]
    if isinstance(details, list):
        return details[0].get("type")
    return details.get("reason") if isinstance(details, dict) else None


def paid(client: TestClient, at: datetime, key: str) -> str:
    created = _book(client, body(at), key=key)
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    order = created.json()["payment"]["provider_order_id"]
    assert _verify(client, job_id, order, payment_id=f"pay_{key}").status_code == 200
    return job_id


def validate(client: TestClient, db: Database, job_id: str) -> Any:
    schedule_every_day(db, "w-1001", "w-2002")
    assert client.put(f"{API}/dev/operations/territories/{TERRITORY}", headers=OPS,
                      json={"name": TERRITORY, "code": "S1T2", "active": True}).status_code in (200, 201)
    assert client.put(f"{OPS_JOBS}/{job_id}/territory", headers=OPS,
                      json={"territory_id": TERRITORY}).status_code == 200
    return client.post(f"{OPS_JOBS}/{job_id}/validate", headers=OPS)


# --- booking rules ----------------------------------------------------------------------------------------------------


def test_a_scheduled_booking_is_created_and_says_so(sched: TestClient, seeded_database: Database) -> None:
    created = _book(sched, body(SOON), key="s1t2-book-0001")
    assert created.status_code == 201, created.text
    assert created.json()["booking_timing"] == "scheduled"
    job = _job(seeded_database, created.json()["id"])
    assert job.booking_timing == "scheduled"
    detail = sched.get(f"{API}/customer/jobs/{job.id}", headers=CUSTOMER)
    assert detail.status_code == 200 and detail.json()["booking_timing"] == "scheduled"
    listed = sched.get(f"{API}/customer/jobs", headers=CUSTOMER).json()["items"]
    assert [i["booking_timing"] for i in listed if i["id"] == job.id] == ["scheduled"]


def test_an_asap_booking_has_no_booking_timing_key(sched: TestClient) -> None:
    created = _book(sched, body(None, "asap"), key="s1t2-book-0002")
    assert created.status_code == 201, created.text
    assert "booking_timing" not in created.json()
    detail = sched.get(f"{API}/customer/jobs/{created.json()['id']}", headers=CUSTOMER).json()
    assert "booking_timing" not in detail


def test_four_hours_notice(sched: TestClient, seeded_database: Database) -> None:
    short = _book(sched, body(NOW + timedelta(hours=3, minutes=59)), key="s1t2-notice-01")
    assert short.status_code == 422 and kind(short) == "schedule_notice_too_short"
    exact = _book(sched, body(NOW + timedelta(hours=4)), key="s1t2-notice-02")
    assert exact.status_code == 201, exact.text


def test_thirty_day_horizon(sched: TestClient) -> None:
    far = _book(sched, body(datetime(2030, 2, 5, 4, 30, tzinfo=UTC)), key="s1t2-horizon-1")
    assert far.status_code == 422 and kind(far) == "schedule_too_far"


def test_a_scheduled_booking_needs_its_time(sched: TestClient, seeded_database: Database) -> None:
    before = len(_rows(seeded_database, Job))
    refused = _book(sched, body(None), key="s1t2-notime-01")
    assert refused.status_code == 422
    assert len(_rows(seeded_database, Job)) == before  # nothing was written


def test_switched_off_a_scheduled_booking_is_still_refused(on: TestClient) -> None:
    refused = _book(on, body(SOON), key="s1t2-off-00001")
    assert refused.status_code == 422 and kind(refused) == "scheduled_not_enabled"


# --- hold at validation, release 24 h before ------------------------------------------------------------------------------


def test_a_scheduled_job_validated_early_waits_and_is_released_24_hours_before(
        sched: TestClient, seeded_database: Database, clock: Clock) -> None:
    job_id = paid(sched, LATER, "s1t2-hold-0001")
    assert _job(seeded_database, job_id).status == "requested"
    response = validate(sched, seeded_database, job_id)
    assert response.status_code == 200, response.text
    assert _job(seeded_database, job_id).status == "validated"  # held: not in the Dispatch Queue yet
    assert "dispatch_ready" not in _events(seeded_database, job_id)
    almost = LATER - RELEASE - timedelta(seconds=1)
    assert release_due_scheduled_jobs(seeded_database, almost, RELEASE) == {"released": [], "skipped": []}
    assert release_due_scheduled_jobs(seeded_database, LATER - RELEASE, RELEASE)["released"] == [job_id]
    assert _job(seeded_database, job_id).status == "ready_for_dispatch"
    assert _events(seeded_database, job_id)[-1] == "dispatch_ready"
    assert release_due_scheduled_jobs(seeded_database, LATER - RELEASE, RELEASE)["released"] == []  # once only


def test_a_scheduled_job_inside_its_window_goes_straight_to_the_queue(sched: TestClient,
                                                                      seeded_database: Database) -> None:
    job_id = paid(sched, SOON, "s1t2-hold-0002")
    assert validate(sched, seeded_database, job_id).status_code == 200
    assert _job(seeded_database, job_id).status == "ready_for_dispatch"


def test_the_runner_has_the_release_task_only_while_switched_on() -> None:
    [task] = [t for t in runner.TASKS if t.name == "scheduled_release"]
    assert task.enabled(make_settings(instant_scheduled_booking_enabled=True))
    assert not task.enabled(make_settings())


# --- the scheduled no-partner cancel ----------------------------------------------------------------------------------


def _queued(client: TestClient, db: Database, key: str) -> str:
    job_id = paid(client, SOON, key)
    assert validate(client, db, job_id).status_code == 200
    assert _job(db, job_id).status == "ready_for_dispatch"
    return job_id


def _run(db: Database, now: datetime, scheduled: int | None = 60) -> dict[str, list[str]]:
    return no_partner.run(db, MockPaymentProvider(), minutes=15, now=now, scheduled_minutes_before=scheduled)


def test_no_asap_15_minute_cancel_for_a_scheduled_job(sched: TestClient, seeded_database: Database) -> None:
    job_id = _queued(sched, seeded_database, "s1t2-np-00001")
    assert _run(seeded_database, NOW + timedelta(hours=2))["cancelled"] == []
    assert _run(seeded_database, SOON - timedelta(minutes=61))["cancelled"] == []
    assert _job(seeded_database, job_id).status == "ready_for_dispatch"


def test_cancelled_with_a_full_refund_60_minutes_before_the_start(sched: TestClient,
                                                                   seeded_database: Database) -> None:
    job_id = _queued(sched, seeded_database, "s1t2-np-00002")
    assert _run(seeded_database, SOON - timedelta(minutes=60))["cancelled"] == [job_id]
    job = _job(seeded_database, job_id)
    assert (job.status, job.cancellation_reason, job.cancelled_by_type, job.cancellation_fee_minor) == (
        "cancelled", "no_partner_assigned", "system", 0)
    [refund] = _rows(seeded_database, Refund)
    assert refund.amount_minor == ADVANCE


def test_switched_off_the_scheduled_cut_off_is_not_applied(sched: TestClient, seeded_database: Database) -> None:
    job_id = _queued(sched, seeded_database, "s1t2-np-00003")
    assert _run(seeded_database, SOON - timedelta(minutes=30), scheduled=None)["cancelled"] == []
    assert _job(seeded_database, job_id).status == "ready_for_dispatch"


def test_a_re_dispatch_never_extends_the_cut_off(sched: TestClient, seeded_database: Database) -> None:
    job_id = _queued(sched, seeded_database, "s1t2-np-00004")
    with seeded_database.session_factory() as session, session.begin():  # an accepted assignment released at -70 min
        session.add(JobEvent(job_id=job_id, event_type="dispatch_reopened", from_status="accepted",
                             to_status="ready_for_dispatch", actor_type="system",
                             created_at=SOON - timedelta(minutes=70)))
    assert _run(seeded_database, SOON - timedelta(minutes=60))["cancelled"] == [job_id]


def test_a_held_job_still_unreleased_at_the_cut_off_is_cancelled(sched: TestClient,
                                                                  seeded_database: Database) -> None:
    job_id = paid(sched, LATER, "s1t2-np-00005")
    assert validate(sched, seeded_database, job_id).status_code == 200
    assert _job(seeded_database, job_id).status == "validated"
    assert _run(seeded_database, LATER - timedelta(minutes=60))["cancelled"] == [job_id]


def test_an_assigned_scheduled_job_is_never_auto_cancelled(sched: TestClient, seeded_database: Database) -> None:
    job_id = _queued(sched, seeded_database, "s1t2-np-00006")
    _set(seeded_database, job_id, status="accepted", assigned_worker_id="w-1001")
    assert _run(seeded_database, SOON - timedelta(minutes=10))["cancelled"] == []


# --- the partner schedule conflict ------------------------------------------------------------------------------------


def _pair(client: TestClient, db: Database, gap_minutes: int, timing: str = "scheduled") -> tuple[str, str]:
    """Job A held by w-1001; job B starts `gap_minutes` after A ends. Both with `timing`."""
    a = _book(client, body(SOON), key=f"s1t2-cf-a-{gap_minutes:04d}{timing[0]}").json()["id"]
    end = SOON + timedelta(minutes=_job(db, a).estimated_duration_minutes)
    b = _book(client, body(end + timedelta(minutes=gap_minutes)), key=f"s1t2-cf-b-{gap_minutes:04d}{timing[0]}")
    assert b.status_code == 201, b.text
    b_id = b.json()["id"]
    _set(db, a, status="accepted", assigned_worker_id="w-1001", booking_timing=timing)
    _set(db, b_id, status="ready_for_dispatch", booking_timing=timing)
    schedule_every_day(db, "w-1001", "w-2002")
    return a, b_id


def _conflicts(db: Database, job_id: str) -> dict[str, str]:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        return schedule_conflicts(session, job)


def test_the_buffer_is_sixty_minutes() -> None:
    assert SCHEDULE_CONFLICT_BUFFER == timedelta(minutes=60)


def test_a_job_inside_the_buffer_conflicts_and_accept_is_refused(sched: TestClient,
                                                                 seeded_database: Database) -> None:
    a, b = _pair(sched, seeded_database, 59)
    assert _conflicts(seeded_database, b) == {"w-1001": a}
    with seeded_database.session_factory() as session:
        with pytest.raises(ApiError) as refused:
            require_schedule_covers(session, session.get(Job, b), "w-1001")
        assert refused.value.details == {"reason": "schedule_conflict", "exclusion_reasons": ["schedule_conflict"],
                                         "conflicting_job_id": a}
        require_schedule_covers(session, session.get(Job, b), "w-2002")  # another partner is free


def test_a_job_just_outside_the_buffer_does_not_conflict(sched: TestClient, seeded_database: Database) -> None:
    _, b = _pair(sched, seeded_database, 60)
    assert _conflicts(seeded_database, b) == {}


def test_two_asap_jobs_keep_the_old_rule(sched: TestClient, seeded_database: Database) -> None:
    _, b = _pair(sched, seeded_database, 0, timing="asap")
    assert _conflicts(seeded_database, b) == {}


def test_the_buffer_is_a_setting_default_60() -> None:
    """Project head 19 Nov (T-86, OD-R1-7): INSTANT_SCHEDULE_CONFLICT_BUFFER_MINUTES, default 60, 0 to 1440."""
    assert make_settings().instant_schedule_conflict_buffer_minutes == 60
    assert conflict_buffer(make_settings()) == timedelta(minutes=60)
    assert conflict_buffer(make_settings(instant_schedule_conflict_buffer_minutes=0)) == timedelta(0)
    assert conflict_buffer(None) == SCHEDULE_CONFLICT_BUFFER
    for bad in (-1, 24 * 60 + 1):
        with pytest.raises(ValidationError):
            make_settings(instant_schedule_conflict_buffer_minutes=bad)


def test_the_configured_buffer_decides_the_conflict(sched: TestClient, seeded_database: Database) -> None:
    a, b = _pair(sched, seeded_database, 60)  # 60 minutes apart: no clash at 60, a clash at 90
    with seeded_database.session_factory() as session:
        job = session.get(Job, b)
        assert schedule_conflicts(session, job, buffer=timedelta(minutes=60)) == {}
        assert schedule_conflicts(session, job, buffer=timedelta(minutes=90)) == {"w-1001": a}
        wide = DispatchService.from_settings(session, NOW, make_settings(instant_schedule_conflict_buffer_minutes=90))
        assert ExclusionReason.SCHEDULE_CONFLICT in {c.worker_id: c for c in wide.find_candidates(job)}[
            "w-1001"].exclusion_reasons
        off = DispatchService.from_settings(session, NOW, make_settings(instant_schedule_conflict_buffer_minutes=0))
        assert ExclusionReason.SCHEDULE_CONFLICT not in {c.worker_id: c for c in off.find_candidates(job)}[
            "w-1001"].exclusion_reasons


@pytest.mark.parametrize(("minutes", "status"), [(None, 409), (0, 200)])
def test_the_accept_route_uses_the_setting(seeded_database: Database, clock: Clock, minutes: int | None,
                                           status: int) -> None:
    flags: dict[str, Any] = {**ALL_ON, "instant_scheduled_booking_enabled": True}
    if minutes is not None:
        flags["instant_schedule_conflict_buffer_minutes"] = minutes
    client = next(_client(seeded_database, clock, **flags))
    a, b = _pair(client, seeded_database, 30)
    [pay] = _rows(seeded_database, Payment, job_id=b)  # the job's advance is captured first (else payment_not_captured)
    assert _verify(client, b, pay.provider_order_id, payment_id=f"pay_cf_{minutes}").status_code == 200
    _set(seeded_database, b, status="assigned", assigned_worker_id="w-1001")  # pre-assigned: the partner accepts
    response = client.post(f"{API}/worker/jobs/{b}/accept", headers=WORKER)
    assert response.status_code == status, response.text
    if status == 409:
        assert response.json()["error"]["details"]["conflicting_job_id"] == a


def test_auto_dispatch_gets_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(database: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        seen.update(kwargs)
        return 0, {}

    from app.autodispatch import ops

    monkeypatch.setattr(ops, "run_auto_dispatch", fake)
    runner._auto_dispatch(None, make_settings(instant_schedule_conflict_buffer_minutes=45), lambda: NOW)
    assert seen["conflict_buffer_minutes"] == 45


def test_dispatch_excludes_the_partner_with_a_conflict(sched: TestClient, seeded_database: Database) -> None:
    a, b = _pair(sched, seeded_database, 30)
    with seeded_database.session_factory() as session:
        job = session.get(Job, b)
        candidates = {c.worker_id: c for c in DispatchService(session, NOW).find_candidates(job)}
    assert ExclusionReason.SCHEDULE_CONFLICT in candidates["w-1001"].exclusion_reasons
    assert ExclusionReason.SCHEDULE_CONFLICT not in candidates["w-2002"].exclusion_reasons


# --- E-140: the staff list ---------------------------------------------------------------------------------------------

STAFF = {"io1": ["io"], "dh4": ["dh"], "dh3": ["dh"], "sa1": ["sa"], "au1": ["au"], "cs1": ["cs"]}
HEADS = {"dh4": "D4", "dh3": "D3"}
LIST = f"{API}/operations/scheduled-jobs"


def who(name: str) -> dict[str, str]:
    return bearer(entra_token(f"oid-{name}"))


@pytest.fixture
def staff_db(seeded_database: Database) -> Database:
    with seeded_database.session_factory() as session, session.begin():
        for name, roles in STAFF.items():
            session.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                                    display_name=name, active=True))
            session.flush()
            for role in roles:
                session.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if name in HEADS:
                session.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=HEADS[name],
                                                      is_head=True, granted_by="test"))
    return seeded_database


def _staff_app(db: Database, enabled: bool = True) -> Iterator[TestClient]:
    app = create_production_app(db, settings={"instant_scheduled_booking_enabled": enabled})
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_the_staff_list_shows_scheduled_jobs_without_customer_data(sched: TestClient, staff_db: Database) -> None:
    soon = _book(sched, body(SOON), key="s1t2-list-0001").json()["id"]
    later = _book(sched, body(LATER), key="s1t2-list-0002").json()["id"]
    _book(sched, body(None, "asap"), key="s1t2-list-0003")  # never listed
    staff = next(_staff_app(staff_db))
    response = staff.get(LIST, headers=who("io1"))
    assert response.status_code == 200, response.text
    page = response.json()
    assert [i["job_id"] for i in page["items"]] == [soon, later] and page["total"] == 2 and not page["has_more"]
    first = page["items"][0]
    assert first["scheduled_at"] == SOON.isoformat()
    assert first["release_at"] == (SOON - RELEASE).isoformat()
    assert first["auto_cancel_at"] == (SOON - timedelta(minutes=60)).isoformat()
    assert first["partner_assigned"] is False and first["reference"]
    text = response.text
    for private in ("22 Brigade Road", "Test Customer", "customer_id", "address", "phone", "latitude"):
        assert private not in text
    _set(staff_db, soon, status="accepted", assigned_worker_id="w-1001")
    held = staff.get(LIST, headers=who("io1")).json()["items"][0]
    assert held["auto_cancel_at"] is None and held["partner_assigned"] is True
    paged = staff.get(f"{LIST}?limit=1&offset=1", headers=who("io1")).json()
    assert [i["job_id"] for i in paged["items"]] == [later] and paged["total"] == 2
    window = staff.get(LIST, params={"from": (LATER - timedelta(hours=1)).isoformat()}, headers=who("io1")).json()
    assert [i["job_id"] for i in window["items"]] == [later]


def test_the_staff_list_roles(sched: TestClient, staff_db: Database) -> None:
    staff = next(_staff_app(staff_db))
    for name in ("io1", "dh4", "sa1", "au1"):
        assert staff.get(LIST, headers=who(name)).status_code == 200, name
    assert staff.get(LIST, headers=who("dh3")).status_code == 403  # a head of another department
    assert staff.get(LIST, headers=who("cs1")).status_code == 403
    assert staff.get(LIST).status_code == 401


def test_the_staff_list_refuses_a_bad_range_and_is_hidden_when_off(staff_db: Database) -> None:
    staff = next(_staff_app(staff_db))
    bad = staff.get(LIST, params={"from": LATER.isoformat(), "to": SOON.isoformat()}, headers=who("io1"))
    assert bad.status_code == 422 and kind(bad) == "range_invalid"
    assert staff.get(f"{LIST}?pincode=012345", headers=who("io1")).status_code == 422
    off = next(_staff_app(staff_db, enabled=False))
    assert off.get(LIST, headers=who("io1")).status_code == 404
