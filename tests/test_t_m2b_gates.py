"""T-M2b (contract S1, E-01, E-02, E-06 to E-15, E-41; handover 10H): the seven onboarding gates, enforced by the server,
through the P4 staff roles; gates 3, 5 and 6 decided by three different people; activation needs an approved service
pincode that is Pilot or Live for Instant. SQLite; the dev applicant token and Entra-shaped staff tokens."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.gates.models import WorkerGateDecision
from app.gates.pincodes import WorkerServicePincode
from app.onboarding.models import WorkerApplication
from app.workers.models import Worker
from tests.gates_support import (
    API, NOT_SERVABLE, SERVABLE, applicant, gates_app, key, onboard_until, reason, seed_staff, submit_all_documents, who,
)


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc")


def gates(client: TestClient, n: int = 1) -> dict[str, str]:
    body = client.get(f"{API}/worker/instant-gates", headers=applicant(n)).json()
    return {str(g["gate"]): g["state"] for g in body["gates"]}


def test_a_new_partner_starts_with_everything_locked_but_gate_1(client: TestClient) -> None:
    body = client.get(f"{API}/worker/instant-gates", headers=applicant()).json()
    assert [g["gate"] for g in body["gates"]] == [1, 2, 3, 4, 5, 6, 7]
    assert [g["name"] for g in body["gates"]] == ["regular_approval", "application", "verification", "subscription",
                                                  "training", "activation", "offers"]
    assert gates(client) == {"1": "open", "2": "locked", "3": "locked", "4": "locked", "5": "locked", "6": "locked",
                             "7": "locked"}
    assert body["next_action"] == "await_regular_approval"
    assert client.get(f"{API}/worker/instant-gates").status_code == 401


def test_the_full_journey_with_four_different_deciders(client: TestClient, db: Database) -> None:
    p = applicant()
    out = onboard_until(client, db, "gate1")
    assert gates(client) == {"1": "passed", "2": "open", "3": "locked", "4": "locked", "5": "locked", "6": "locked",
                             "7": "locked"}
    out = onboard_until_from_gate1(client, db, out)
    assert gates(client) == {str(n): "passed" for n in range(1, 8)} | {"7": "open"}
    assert client.get(f"{API}/worker/instant-gates", headers=p).json()["next_action"] == "go_online"
    with db.session_factory() as session:
        decided = {(d.gate, d.decided_by) for d in session.scalars(select(WorkerGateDecision))}
        assert decided == {(1, "stf-pm1"), (3, "stf-vo1"), (5, "stf-tr1"), (6, "stf-io1")}
        worker = session.get(Worker, out["worker_id"])
        assert worker is not None and worker.active is True
        kinds = {e.kind for e in session.scalars(select(StaffAuditEvent))}
        assert {"worker.identity_linked", "application.review_started", "kyc.document_decided", "application.decided",
                "training.assigned", "training.assessed", "worker.activated"} <= kinds
        assert [r.pincode for r in session.scalars(select(WorkerServicePincode))] == [SERVABLE]


def onboard_until_from_gate1(client: TestClient, db: Database, first: dict) -> dict:
    """The helper registers gate 1 itself (idempotent: the same reference is a no-op), so run it to the end."""
    return onboard_until(client, db, "activate")


def test_gate_order_is_enforced_for_every_step(client: TestClient, db: Database) -> None:
    p = applicant()
    early = client.post(f"{API}/worker/applications", headers=p, json={"name": "Kiran Rao",
                                                                       "service_categories": ["cleaning"]})
    assert early.status_code == 409 and reason(early) == "gate_order" and early.json()["error"]["details"][
        "open_gates"] == [1]
    trial = client.post(f"{API}/worker/subscription/trial", headers={**p, **key(1)})
    assert trial.status_code == 409 and reason(trial) == "gate_order"
    onboard_until(client, db, "apply")
    trial = client.post(f"{API}/worker/subscription/trial", headers={**p, **key(2)})
    assert trial.status_code == 409 and reason(trial) == "gate_order"  # gate 3 (verification) not passed
    out = onboard_until(client, db, "verify", n=2)
    train = client.post(f"{API}/operations/workers/{out['worker_id']}/training", headers=who("tr1"),
                        json={"training_id": "course-cleaning-sop"})
    assert train.status_code == 409 and reason(train) == "gate_order"  # gate 4 (trial) not passed
    activate = client.post(f"{API}/operations/workers/{out['worker_id']}/activation", headers=who("io1"),
                           json={"action": "activate", "reason_code": "ok"})
    assert activate.status_code == 409 and reason(activate) == "gate_order"
    assert activate.json()["error"]["details"]["open_gates"] == [4, 5]
    with db.session_factory() as session:
        assert session.get(Worker, out["worker_id"]).active is False  # type: ignore[union-attr]


def test_the_trial_is_seven_days_once_and_idempotent(client: TestClient, db: Database) -> None:
    out = onboard_until(client, db, "verify")
    p = out["applicant"]
    first = client.post(f"{API}/worker/subscription/trial", headers={**p, **key(7)})
    assert first.status_code == 201
    body = first.json()
    assert (body["plan"], body["status"]) == ("solo", "trial")
    assert body["trial_ends_at"].startswith("2030-01-08T06:00:00")  # 7 days after the test clock
    replay = client.post(f"{API}/worker/subscription/trial", headers={**p, **key(7)})
    assert replay.status_code == 200 and replay.json() == body
    again = client.post(f"{API}/worker/subscription/trial", headers={**p, **key(8)})
    assert again.status_code == 409 and reason(again) == "trial_already_used"
    assert client.get(f"{API}/worker/subscription", headers=p).json() == body
    assert client.get(f"{API}/worker/subscription", headers=applicant(2)).json() == {
        "plan": None, "status": "none", "trial_ends_at": None, "expires_at": None}


def test_the_trial_expires_after_its_days(db: Database, tmp_path: Path) -> None:
    from datetime import timedelta

    from tests.gates_support import NOW

    clock = [NOW]
    for client in gates_app(db, tmp_path / "kyc", now=lambda: clock[0]):
        out = onboard_until(client, db, "trial")
        sub = lambda: client.get(f"{API}/worker/subscription", headers=out["applicant"]).json()["status"]  # noqa: E731
        assert sub() == "trial"
        clock[0] = NOW + timedelta(days=6, hours=23)
        assert sub() == "trial"
        clock[0] = NOW + timedelta(days=7)
        assert sub() == "expired"
        assert gates(client)["4"] == "failed"


def test_three_different_people_decide_gates_3_5_and_6(client: TestClient, db: Database) -> None:
    p = applicant()
    client.put(f"{API}/operations/partner-identities/uid-p1/regular-approval", headers=who("pm1"),
               json={"regular_approval_ref": "FS-1", "reason_code": "ok"})
    created = client.post(f"{API}/worker/applications", headers=p, json={"name": "Kiran", "service_categories": ["cleaning"]})
    app_id = created.json()["id"]
    submit_all_documents(client, p)
    base = f"{API}/operations/worker-applications/{app_id}"
    client.post(f"{base}/start-review", headers=who("vt"))
    for doc in ("aadhaar", "bank", "photo"):
        client.post(f"{base}/documents/{doc}/decision", headers=who("vt"), json={"decision": "verified"})
    approved = client.post(f"{base}/decision", headers=who("vt"), json={
        "decision": "approved", "reason_code": "kyc_ok", "service_pincodes": [SERVABLE]})
    assert approved.status_code == 200
    worker_id = approved.json()["worker_id"]
    client.post(f"{API}/worker/subscription/trial", headers={**p, **key(1)})
    # `vt` verified this partner (gate 3): they may not also be the trainer (gate 5)
    assigned = client.post(f"{API}/operations/workers/{worker_id}/training", headers=who("vt"),
                           json={"training_id": "course-cleaning-sop"})
    assert assigned.status_code == 200
    from tests.gates_support import _complete_training

    _complete_training(client, db, worker_id, assigned.json()["id"])
    refused = client.post(f"{API}/operations/training/{assigned.json()['id']}/assessment", headers=who("vt"),
                          json={"result": "pass", "score": 80})
    assert refused.status_code == 409 and reason(refused) == "separation_of_duties"
    assert gates(client)["5"] == "open"  # nothing was written
    ok = client.post(f"{API}/operations/training/{assigned.json()['id']}/assessment", headers=who("tr1"),
                     json={"result": "pass", "score": 80})
    assert ok.status_code == 200
    # `vt` (gate 3) may not activate either; `tr1` (gate 5) neither; `io1` may
    from app.staff.models import StaffRole, StaffRoleGrant

    with db.session_factory() as session, session.begin():
        session.add(StaffRoleGrant(id="g-vt-io", staff_id="stf-vt", role="io", granted_by="test"))
        session.add(StaffRoleGrant(id="g-tr1-io", staff_id="stf-tr1", role="io", granted_by="test"))
        assert StaffRole.IO.value == "io"
    body = {"action": "activate", "reason_code": "ok"}
    for name in ("vt", "tr1"):
        denied = client.post(f"{API}/operations/workers/{worker_id}/activation", headers=who(name), json=body)
        assert denied.status_code == 409 and reason(denied) == "separation_of_duties", name
    assert client.post(f"{API}/operations/workers/{worker_id}/activation", headers=who("io1"), json=body).status_code == 200
    # deactivation is never blocked by the rule: the verifier (vt, now also IO) may deactivate
    off = client.post(f"{API}/operations/workers/{worker_id}/activation", headers=who("vt"),
                      json={"action": "deactivate", "reason_code": "safety"})
    assert off.status_code == 200 and off.json()["instant_active"] is False
    assert gates(client)["6"] == "failed"


def test_activation_needs_an_approved_servable_pincode(client: TestClient, db: Database) -> None:
    out = onboard_until(client, db, "train", pincodes=[NOT_SERVABLE])
    activate = client.post(f"{API}/operations/workers/{out['worker_id']}/activation", headers=who("io1"),
                           json={"action": "activate", "reason_code": "ok"})
    assert activate.status_code == 409 and reason(activate) == "no_servable_pincode"
    assert activate.json()["error"]["details"]["approved_pincodes"] == [NOT_SERVABLE]
    # a worker approved for no pincode at all is refused the same way
    out2 = onboard_until(client, db, "train", n=2, pincodes=None)
    with db.session_factory() as session, session.begin():
        for row in session.scalars(select(WorkerServicePincode).where(WorkerServicePincode.worker_id == out2["worker_id"])):
            session.delete(row)
    refused = client.post(f"{API}/operations/workers/{out2['worker_id']}/activation", headers=who("io1"),
                          json={"action": "activate", "reason_code": "ok"})
    assert refused.status_code == 409 and reason(refused) == "no_servable_pincode"
    with db.session_factory() as session:
        assert not session.get(Worker, out["worker_id"]).active  # type: ignore[union-attr]


def test_activation_is_idempotent_and_reports_the_state(client: TestClient, db: Database) -> None:
    out = onboard_until(client, db, "activate")
    url = f"{API}/operations/workers/{out['worker_id']}/activation"
    again = client.post(url, headers=who("io1"), json={"action": "activate", "reason_code": "again"})
    assert again.status_code == 200 and again.json()["instant_active"] is True
    with db.session_factory() as session:
        assert len(list(session.scalars(select(WorkerGateDecision).where(WorkerGateDecision.gate == 6)))) == 1
    view = client.get(url, headers=who("au1")).json()
    assert view["instant_active"] and view["servable_pincodes"] == [SERVABLE] and view["activated_at"]
    assert client.get(url, headers=who("cs1")).status_code == 403


def test_roles_and_departments(client: TestClient, db: Database) -> None:
    out = onboard_until(client, db, "apply")
    base = f"{API}/operations/worker-applications/{out['application_id']}"
    for name in ("cs1", "tr1", "io1", "pm1"):
        denied = client.post(f"{base}/start-review", headers=who(name))
        assert denied.status_code == 403 and reason(denied) == "role_required", name
    assert client.get(f"{API}/operations/worker-applications", headers=who("cs1")).status_code == 403
    listed = client.get(f"{API}/operations/worker-applications", headers=who("au1")).json()
    assert listed["total"] == 1 and "phone" not in listed["items"][0]
    detail = client.get(base, headers=who("vo1")).json()
    assert detail["phone"].startswith("******") and len(detail["phone"]) == 10  # masked to the last 4
    # the Training Officer sees the list and the masked application, but no document file
    assert client.get(f"{API}/operations/worker-applications", headers=who("tr1")).json()["total"] == 1
    assert client.get(base, headers=who("tr1")).json()["phone"].startswith("******")
    file = client.get(f"{base}/documents/aadhaar/file", headers=who("tr1"))
    assert file.status_code == 403 and reason(file) == "role_required"
    # Instant Ops too (gate 6 picks from the same list), again without the files
    assert client.get(f"{API}/operations/worker-applications", headers=who("io1")).json()["total"] == 1
    assert client.get(base, headers=who("io1")).json()["phone"].startswith("******")
    assert reason(client.get(f"{base}/documents/aadhaar/file", headers=who("io1"))) == "role_required"
    # a DH acts only as head of D11 (verification) / D4 (activation) / D2 (gate 1)
    assert client.get(base, headers=who("dh2")).status_code == 403  # heads D2, not D11
    assert client.get(base, headers=who("dh11")).status_code == 200
    gate1 = client.put(f"{API}/operations/partner-identities/uid-p9/regular-approval", headers=who("dh4"),
                       json={"regular_approval_ref": "FS-9", "reason_code": "ok"})
    assert gate1.status_code == 403 and reason(gate1) == "department_scope"
    assert client.put(f"{API}/operations/partner-identities/uid-p9/regular-approval", headers=who("dh2"),
                      json={"regular_approval_ref": "FS-9", "reason_code": "ok"}).status_code == 200
    assert client.post(f"{API}/operations/workers/{out.get('worker_id', 'w-x')}/activation", headers=who("dh2"),
                       json={"action": "activate", "reason_code": "x"}).status_code == 403
    for name in ("cs1", "io1"):  # not a verifier
        assert client.put(f"{API}/operations/partner-identities/uid-p9/regular-approval", headers=who(name),
                          json={"regular_approval_ref": "FS-9", "reason_code": "ok"}).status_code == 403


def test_gate_1_is_idempotent_and_refuses_a_different_reference(client: TestClient) -> None:
    url = f"{API}/operations/partner-identities/uid-p5/regular-approval"
    body = {"regular_approval_ref": "FS-5", "reason_code": "ok"}
    assert client.put(url, headers=who("pm1"), json=body).status_code == 200
    assert client.put(url, headers=who("pm1"), json=body).status_code == 200
    other = client.put(url, headers=who("pm1"), json={**body, "regular_approval_ref": "FS-6"})
    assert other.status_code == 409 and reason(other) == "identity_already_linked"
    assert client.put(url, headers=who("pm1"), json={"reason_code": "ok"}).status_code == 422
    assert client.put(url, headers=who("pm1"), json={**body, "extra": 1}).status_code == 422


def test_a_rejected_application_fails_gate_3_and_creates_no_worker(client: TestClient, db: Database) -> None:
    out = onboard_until(client, db, "apply")
    base = f"{API}/operations/worker-applications/{out['application_id']}"
    client.post(f"{base}/start-review", headers=who("vo1"))
    no_reason = client.post(f"{base}/decision", headers=who("vo1"), json={"decision": "rejected"})
    assert no_reason.status_code == 422
    rejected = client.post(f"{base}/decision", headers=who("vo1"), json={"decision": "rejected",
                                                                         "reason_code": "documents_unclear"})
    assert rejected.status_code == 200 and rejected.json()["worker_id"] is None
    assert gates(client)["3"] == "failed"
    with db.session_factory() as session:
        assert session.scalars(select(Worker).where(Worker.auth_subject == "uid-p1")).first() is None


def test_incomplete_documents_refuse_the_approval_and_record_no_gate(client: TestClient, db: Database) -> None:
    p = applicant()
    client.put(f"{API}/operations/partner-identities/uid-p1/regular-approval", headers=who("pm1"),
               json={"regular_approval_ref": "FS-1", "reason_code": "ok"})
    app_id = client.post(f"{API}/worker/applications", headers=p, json={"name": "Kiran", "service_categories": [
        "cleaning"]}).json()["id"]
    base = f"{API}/operations/worker-applications/{app_id}"
    client.post(f"{base}/start-review", headers=who("vo1"))
    refused = client.post(f"{base}/decision", headers=who("vo1"), json={"decision": "approved", "reason_code": "x"})
    assert refused.status_code == 409 and reason(refused) == "kyc_incomplete"
    with db.session_factory() as session:
        assert session.scalars(select(WorkerGateDecision).where(WorkerGateDecision.gate == 3)).first() is None
        assert session.scalars(select(WorkerApplication)).one().status == "under_review"


def test_the_earlier_operations_routes_are_gone_while_gates_are_enforced(client: TestClient, db: Database) -> None:
    """The legacy `operations` role (IO) cannot decide an application any more: the P4 route needs VO."""
    from tests.production_auth import OPS_OID, entra_token
    from app.staff.models import StaffMember, StaffRole, StaffRoleGrant
    from tests.production_auth import TENANT
    from tests.conftest import bearer

    with db.session_factory() as session, session.begin():
        session.add(StaffMember(id="stf-legacy", entra_tenant_id=TENANT, entra_object_id=OPS_OID, display_name="legacy",
                                active=True))
        session.flush()
        session.add(StaffRoleGrant(id="g-legacy", staff_id="stf-legacy", role=StaffRole.OPERATIONS.value,
                                   granted_by="test"))
    out = onboard_until(client, db, "apply")
    legacy = bearer(entra_token(OPS_OID))
    base = f"{API}/operations/worker-applications/{out['application_id']}"
    assert client.post(f"{base}/start-review", headers=legacy).status_code == 403
    assert client.get(base, headers=legacy).status_code == 403
    # ... and with enforcement off the earlier routes are served (the legacy role works)
    for off_client in gates_app(db, Path(__file__).parent, instant_gates_enforced=False, kyc_storage_provider="none",
                                kyc_local_dir=None, kyc_retention_days=None):
        assert off_client.post(f"{base}/start-review", headers=legacy).status_code == 200
