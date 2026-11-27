"""Test support for the onboarding gates and the KYC store (T-M2b): one app with the partner (dev applicant) and staff
(Entra-shaped, P4 roles) realms over the same database, gates enforced, a local development KYC store in a temp folder.
Synthetic data; no network."""

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.db.session import Database, real_sqlite_transactions
from app.main import create_app
from app.service_area.table import load_service_area_table, seed_service_area_table
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.conftest import bearer, make_settings
from tests.evidence_fakes import jpeg_bytes
from tests.production_auth import TENANT, entra_token, verifier

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
API = "/api/v1"
SERVABLE, NOT_SERVABLE = "530002", "530057"  # Instant pilot / Instant not served in the test area list
STAFF = {"pm1": ["pm"], "vo1": ["vo"], "vo2": ["vo"], "tr1": ["tr"], "tr2": ["tr"], "io1": ["io"], "cs1": ["cs"],
         "vt": ["vo", "tr"], "dh2": ["dh"], "dh11": ["dh"], "dh4": ["dh"], "au1": ["au"], "qr1": ["qr"], "fa1": ["fa"],
         "fo1": ["fo"], "dh7": ["dh"], "oc1": ["oc"]}
HEADS = {"dh2": "D2", "dh11": "D11", "dh4": "D4", "dh7": "D7"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF = b"%PDF-1.4\n" + b"0" * 64


def applicant(n: int = 1) -> dict[str, str]:
    return bearer(f"dev-applicant:uid-p{n}:+91900000001{n}")


def who(name: str) -> dict[str, str]:
    return bearer(entra_token(f"oid-{name}"))


def key(n: int) -> dict[str, str]:
    return {"Idempotency-Key": f"00000000-0000-4000-8000-{n:012d}"}


def seed_staff(db: Database) -> None:
    real_sqlite_transactions(db.engine)
    with db.session_factory() as session, session.begin():
        seed_service_area_table(session, load_service_area_table(CSV), actor="seed-script", now=NOW)
        for name, roles in STAFF.items():
            session.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                                    display_name=name, active=True))
            session.flush()
            for role in roles:
                session.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if name in HEADS:
                session.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=HEADS[name],
                                                      is_head=True, granted_by="test"))


def gates_app(db: Database, kyc_dir: Path, *, now: Any = None, kyc_encryptor: Any = None,
              **settings: Any) -> Iterator[TestClient]:
    options: dict[str, Any] = {
        "instant_worker_onboarding_enabled": True, "instant_gates_enforced": True,
        # Legacy trial journeys are deliberately isolated in the older test
        # fixtures.  UAT and production retain the client-confirmed default:
        # paid subscription required, no free trial.
        "subscription_trial_enabled": True,
        "staff_department_scoping": "enforced",  # a DH acts only for the department they head
        "kyc_storage_provider": "local_dev", "kyc_local_dir": str(kyc_dir), "kyc_retention_days": 30}
    options.update(settings)
    app = create_app(make_settings(**options), database=db, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider(),  # also gives the dev customer-account tokens
                     staff_verifier=verifier(), kyc_encryptor=kyc_encryptor)
    clock = now if now is not None else (lambda: NOW)
    app.dependency_overrides[get_now] = clock
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def reason(response: Any) -> str | None:
    details = response.json()["error"]["details"]
    return details.get("reason") if isinstance(details, dict) else None


def upload_file(client: TestClient, who_: dict[str, str], doc_type: str, content: bytes, content_type: str) -> str:
    """Intent -> content -> complete; returns the verified upload id."""
    intent = client.post(f"{API}/worker/applications/me/uploads", headers=who_,
                         json={"doc_type": doc_type, "content_type": content_type, "size_bytes": len(content)})
    assert intent.status_code == 201, intent.text
    upload_id = intent.json()["upload_id"]
    put = client.put(f"{API}/worker/applications/me/uploads/{upload_id}/content", headers=who_, content=content)
    assert put.status_code == 200, put.text
    done = client.post(f"{API}/worker/applications/me/uploads/{upload_id}/complete", headers=who_,
                       json={"sha256": hashlib.sha256(content).hexdigest()})
    assert done.status_code == 200 and done.json()["status"] == "verified", done.text
    return upload_id


def submit_all_documents(client: TestClient, who_: dict[str, str]) -> dict[str, str]:
    """Aadhaar (pdf), bank (png) and photo (jpeg) with their files; returns doc_type -> upload id."""
    files = {"aadhaar": (PDF, "application/pdf", "9012"), "bank": (PNG, "image/png", "4321"),
             "photo": (jpeg_bytes(), "image/jpeg", None)}
    uploads: dict[str, str] = {}
    for doc, (content, content_type, last4) in files.items():
        uploads[doc] = upload_file(client, who_, doc, content, content_type)
        body: dict[str, Any] = {"declaration": True, "upload_id": uploads[doc]}
        if last4:
            body["number_last4"] = last4
        put = client.put(f"{API}/worker/applications/me/documents/{doc}", headers=who_, json=body)
        assert put.status_code == 200, put.text
    return uploads


def onboard_until(client: TestClient, db: Database, step: str, n: int = 1, pincodes: list[str] | None = None) -> dict[str, Any]:
    """Drives one partner through the gates up to and including `step`: gate1, apply, verify, trial, train, activate.
    Deciders: pm1, vo1, tr1, io1 (four different people)."""
    p = applicant(n)
    out: dict[str, Any] = {"applicant": p}
    steps = ["gate1", "apply", "verify", "trial", "train", "activate"]
    upto = steps.index(step)
    client.put(f"{API}/operations/partner-identities/uid-p{n}/regular-approval", headers=who("pm1"),
               json={"regular_approval_ref": f"FS-{n}", "reason_code": "regular_approved"}).raise_for_status()
    if upto >= 1:
        created = client.post(f"{API}/worker/applications", headers=p, json={
            "name": "Kiran Rao", "service_categories": ["cleaning"], "home_pincode": SERVABLE,
            "requested_pincodes": [SERVABLE]})
        assert created.status_code == 201, created.text
        out["application_id"] = created.json()["id"]
        submit_all_documents(client, p)
    if upto >= 2:
        base = f"{API}/operations/worker-applications/{out['application_id']}"
        assert client.post(f"{base}/start-review", headers=who("vo1")).status_code == 200
        for doc in ("aadhaar", "bank", "photo"):
            r = client.post(f"{base}/documents/{doc}/decision", headers=who("vo1"), json={"decision": "verified"})
            assert r.status_code == 200, r.text
        decided = client.post(f"{base}/decision", headers=who("vo1"), json={
            "decision": "approved", "reason_code": "kyc_ok", "service_pincodes": pincodes or [SERVABLE]})
        assert decided.status_code == 200, decided.text
        out["worker_id"] = decided.json()["worker_id"]
    if upto >= 3:
        trial = client.post(f"{API}/worker/subscription/trial", headers={**p, **key(100 + n)})
        assert trial.status_code == 201, trial.text
    if upto >= 4:
        assigned = client.post(f"{API}/operations/workers/{out['worker_id']}/training", headers=who("tr1"),
                               json={"training_id": _first_course()})
        assert assigned.status_code == 200, assigned.text
        out["assignment_id"] = assigned.json()["id"]
        _complete_training(client, db, out["worker_id"], out["assignment_id"])
        passed = client.post(f"{API}/operations/training/{out['assignment_id']}/assessment", headers=who("tr1"),
                             json={"result": "pass", "score": 90})
        assert passed.status_code == 200, passed.text
    if upto >= 5:
        activated = client.post(f"{API}/operations/workers/{out['worker_id']}/activation", headers=who("io1"),
                                json={"action": "activate", "reason_code": "all_gates_passed"})
        assert activated.status_code == 200, activated.text
    return out


def _first_course() -> str:
    from app.training.catalog import COURSES

    return next(iter(COURSES))


def _complete_training(client: TestClient, db: Database, worker_id: str, assignment_id: str) -> None:
    """The partner finishes the course (domain rule: assessment follows completion). The partner's own training routes
    need an ACTIVE worker, so the test advances the assignment through the service layer instead."""
    from app.training import service as training
    from app.training.models import WorkerTrainingAssignment

    with db.session_factory() as session, session.begin():
        assignment = session.get(WorkerTrainingAssignment, assignment_id)
        assert assignment is not None
        training.start(assignment, NOW)
        training.update_progress(assignment, 100, NOW)
        training.complete(assignment, NOW)
