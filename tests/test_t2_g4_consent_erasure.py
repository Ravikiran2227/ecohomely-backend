"""G4 (handover v1.25 10I): `consent_records` rows are deleted only through the audited two-person erasure; PostgreSQL
refuses any other DELETE and every TRUNCATE (migration 0041). Also the 0041 hold proposals: decided once.

API tests: file-backed SQLite with Firebase emulator staff tokens. Database tests: migration 0041 on a temporary SQLite
file and T2's disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`)."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401
from app.audit.models import StaffAuditEvent
from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR
from app.consent import erasure
from app.consent.models import ConsentErasureRequest, ConsentRecord, ConsentSource, SubjectType
from app.consent.service import record as record_consent
from app.core.clock import get_now
from app.core.errors import ApiError
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.main import create_app
from app.staff.models import StaffMember
from app.staff.models import StaffRole as R
from app.staff.service import grant_role
from tests.conftest import make_settings
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, _exec, _scalar, _worker_and_job
from tests.test_t2_staff_realm import EMULATOR, PROJECT, TENANT, bearer, client_for, reason, staff_token

API = "/api/v1/operations/consent-erasures"
NOW = datetime(2030, 1, 8, 5, 0, tzinfo=UTC)
HEAD = "0041_t2_consent_erasure_holds"
STAFF = {"cm1": [R.CM], "cm2": [R.CM], "sa1": [R.SA], "au1": [R.AU], "cs1": [R.CS]}


@pytest.fixture(autouse=True)
def _emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, EMULATOR)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'g4.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        for uid, roles in STAFF.items():
            member = StaffMember(id=f"stf-{uid}", entra_tenant_id=TENANT, entra_object_id=uid,
                                 display_name=f"Staff {uid}", active=True)
            session.add(member)
            session.flush()
            for role in roles:
                grant_role(session, member, role, "test")
        for subject, purpose in (("cust-1", "marketing"), ("cust-1", "service_feedback"), ("cust-2", "marketing")):
            _consent(session, subject, purpose)
    yield db
    db.dispose()


def _consent(session: Session, subject: str, purpose: str) -> None:
    record_consent(session, subject_type=SubjectType.CUSTOMER, subject_id=subject, channel="push", purpose=purpose,
                   opt_in=True, text_version="t-1", source=ConsentSource.APP, recorded_by=f"customer:{subject}", now=NOW)


@pytest.fixture
def api(database: Database) -> Iterator[TestClient]:
    application = create_app(make_settings(staff_auth_provider="firebase", staff_firebase_project_id=PROJECT,
                                           firebase_auth_emulator_host=EMULATOR, staff_department_scoping="enforced"),
                             database=database)
    application.dependency_overrides[get_now] = lambda: NOW
    with client_for(application) as client:
        yield client


def who(uid: str, idem: str | None = None) -> dict[str, str]:
    headers = bearer(staff_token(uid))
    return headers if idem is None else {**headers, "Idempotency-Key": f"test-key-{idem}"}  # 8+ characters


def subjects(database: Database) -> list[str]:
    with database.session_factory() as session:
        return sorted(session.scalars(select(ConsentRecord.subject_id)))


BODY = {"subject_type": "customer", "subject_id": "cust-1", "reason_code": "subject_request", "note": "ticket t-1"}


def test_cm_requests_a_different_cm_or_sa_approves_and_only_that_subject_is_erased(api: TestClient,
                                                                                   database: Database) -> None:
    for uid in ("cs1", "sa1", "au1"):  # only Compliance asks
        assert api.post(API, json=BODY, headers=who(uid, "x1")).status_code == 403
    created = api.post(API, json=BODY, headers=who("cm1", "r1"))
    assert created.status_code == 201 and created.json()["status"] == "pending"
    assert created.json()["consent_rows_now"] == 2
    item = created.json()["id"]
    assert api.post(API, json=BODY, headers=who("cm1", "r1")).json()["id"] == item  # idempotent replay
    assert reason(api.post(API, json=BODY, headers=who("cm2", "r2"))) == "erasure_pending"
    assert reason(api.post(f"{API}/{item}/decision", json={"decision": "approve"}, headers=who("cm1"))) == \
        "separation_of_duties"
    assert api.post(f"{API}/{item}/decision", json={"decision": "approve"}, headers=who("au1")).status_code == 403
    assert subjects(database) == ["cust-1", "cust-1", "cust-2"]  # nothing erased yet
    approved = api.post(f"{API}/{item}/decision", json={"decision": "approve"}, headers=who("sa1"))
    assert approved.status_code == 200
    assert (approved.json()["status"], approved.json()["erased_count"], approved.json()["consent_rows_now"]) == (
        "approved", 2, 0)
    assert subjects(database) == ["cust-2"]
    assert reason(api.post(f"{API}/{item}/decision", json={"decision": "reject", "reason_code": "x"},
                           headers=who("cm2"))) == "already_decided"
    with database.session_factory() as session:
        kinds = [(e.kind, e.actor) for e in session.scalars(select(StaffAuditEvent).order_by(StaffAuditEvent.id))]
        afters = [e.after for e in session.scalars(select(StaffAuditEvent).where(StaffAuditEvent.kind == "consent.erased"))]
    assert kinds == [("consent.erasure_requested", "stf-cm1"), ("consent.erasure_decided", "stf-sa1"),
                     ("consent.erased", "stf-sa1")]
    assert afters == [{"request": item, "erased_count": 2}]  # counts only, never a consent row
    listed = api.get(API, params={"status": "approved"}, headers=who("au1")).json()
    assert [i["id"] for i in listed["items"]] == [item]


def test_a_rejection_needs_a_reason_and_erases_nothing(api: TestClient, database: Database) -> None:
    item = api.post(API, json=BODY, headers=who("cm1", "r1")).json()["id"]
    assert reason(api.post(f"{API}/{item}/decision", json={"decision": "reject"}, headers=who("cm2"))) == \
        "reason_required"
    rejected = api.post(f"{API}/{item}/decision", json={"decision": "reject", "reason_code": "legal_hold"},
                        headers=who("cm2"))
    assert rejected.json()["status"] == "rejected" and rejected.json()["erased_count"] is None
    assert subjects(database) == ["cust-1", "cust-1", "cust-2"]
    assert api.get(f"{API}/ce-999", headers=who("cm1")).status_code == 404


# --- PostgreSQL / SQLite: the database guards (migration 0041) -------------------------------------------------------


def _consent_row(url: str, subject: str) -> None:
    _exec(url, "INSERT INTO consent_records (subject_type, subject_id, channel, purpose, opt_in, text_version, source, "
               f"recorded_by, recorded_at) VALUES ('customer', '{subject}', 'push', 'marketing', TRUE, 't-1', 'app', "
               "'customer', '2030-01-08 05:00:00+00')")


def _path_erase(url: str, subject: str) -> int:
    """Request + approve through `app.consent.erasure` on the migrated database (two people)."""
    with Session(create_engine(url)) as session, session.begin():
        row = erasure.request(session, subject_type=SubjectType.CUSTOMER, subject_id=subject, reason_code="test",
                              note=None, actor="stf-cm1", roles=frozenset({"cm"}), now=NOW)
        ref = erasure.item_id(row)
    with Session(create_engine(url)) as session, session.begin():
        erasure.decide(session, ref=ref, approve=True, reason_code=None, actor="stf-sa1", roles=frozenset({"sa"}),
                       now=NOW)
        decided: Any = session.get(ConsentErasureRequest, int(ref[3:]))
        return int(decided.erased_count)


def test_only_the_erasure_path_deletes_consent_rows(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    for subject in ("cust-1", "cust-1", "cust-2"):
        _consent_row(url, subject)
    postgres = url.startswith("postgresql")
    if postgres:
        with pytest.raises(REFUSED, match="approved two-person erasure"):
            _exec(url, "DELETE FROM consent_records")
        with pytest.raises(REFUSED, match="cannot be truncated"):
            _exec(url, "TRUNCATE consent_records")
        with pytest.raises(REFUSED, match="approved two-person erasure"):  # a forged setting without an approval
            _exec(url, "SELECT set_config('ecohomely.consent_erasure', '1', true); DELETE FROM consent_records")
    assert _scalar(url, "SELECT COUNT(*) FROM consent_records") == 3
    assert _path_erase(url, "cust-1") == 2
    assert _scalar(url, "SELECT COUNT(*) FROM consent_records") == 1
    if postgres:  # an approved request for cust-1 does not open the door for cust-2
        with pytest.raises(REFUSED, match="approved two-person erasure"):
            _exec(url, "SELECT set_config('ecohomely.consent_erasure', '1', true); "
                       "DELETE FROM consent_records WHERE subject_id = 'cust-2'")
        with pytest.raises(REFUSED, match="decided once"):
            _exec(url, "UPDATE consent_erasure_requests SET state = 'rejected'")
        _worker_and_job(url)  # a hold proposal row, so the row-level DELETE trigger has something to refuse
        _exec(url, "INSERT INTO payout_hold_proposals (worker_id, reason, proposed_by, proposed_at, state) "
                   "VALUES ('w-1', 'bank_changed', 'stf-fo1', '2030-01-08 05:00:00+00', 'pending')")
        for table in ("consent_erasure_requests", "payout_hold_proposals"):
            with pytest.raises(REFUSED, match="decided once"):
                _exec(url, f"DELETE FROM {table}")
            with pytest.raises(REFUSED, match="decided once"):
                _exec(url, f"TRUNCATE {table}")
    assert _scalar(url, "SELECT COUNT(*) FROM consent_records") == 1


def test_two_people_and_one_pending_request_per_subject_in_the_database(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    insert = ("INSERT INTO consent_erasure_requests (subject_type, subject_id, reason_code, requested_by, "
              "requested_at, state{cols}) VALUES ('customer', 'cust-1', 'r', 'stf-cm1', '2030-01-08 05:00:00+00', "
              "{vals})")
    with pytest.raises(REFUSED):  # decided by the requester
        _exec(url, insert.format(cols=", decided_by, decided_at", vals="'approved', 'stf-cm1', '2030-01-08 05:00:00+00'"))
    _exec(url, insert.format(cols="", vals="'pending'"))
    with pytest.raises(REFUSED):  # a second pending request for the same subject
        _exec(url, insert.format(cols="", vals="'pending'"))


def test_downgrade_0041_is_refused_with_rows_and_clean_without(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    command.downgrade(_config(url), "0040_t_support_tickets")
    assert not {"consent_erasure_requests", "payout_hold_proposals"} & _tables(url)
    command.upgrade(_config(url), HEAD)
    _consent_row(url, "cust-1")
    _path_erase(url, "cust-1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0041"):
        command.downgrade(_config(url), "0040_t_support_tickets")


def _tables(url: str) -> set[str]:
    from sqlalchemy import inspect

    return set(inspect(create_engine(url)).get_table_names())


def test_the_service_refuses_a_second_decision_and_a_self_decision() -> None:
    db = Database("sqlite://")
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session:
        row = erasure.request(session, subject_type=SubjectType.WORKER, subject_id="w-1", reason_code="r", note=None,
                              actor="a", roles=frozenset(), now=NOW)
        with pytest.raises(ApiError) as refused:
            erasure.decide(session, ref=erasure.item_id(row), approve=True, reason_code=None, actor="a",
                           roles=frozenset(), now=NOW)
        assert refused.value.details["reason"] == "separation_of_duties"
