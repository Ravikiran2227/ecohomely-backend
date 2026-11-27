"""Phase 1: the cross-repository API contract scenario.

Drives the REAL routes (the same lifecycle as `tests/test_e2e_booking_lifecycle.py`
plus rejection, expiry and error cases) and records every request body a
client sends and every response body it parses, by name:

    customer.*  Customer App   (`/customer/...`)
    worker.*    Worker App     (`/worker/...`, and its dev decision simulator)
    ops.*       Management App (`/dev/operations/...`, `/dev/dispatch/...`, `/health`)
    error.*     the shared error envelope, as every client maps it

`tests/contract/fixtures/<name>.json` holds one recorded run (written by
`python -m tests.contract.export`). `test_api_contract_fixtures.py` re-runs
the scenario and fails when a response no longer has a fixture's SHAPE
(field names, JSON types, nesting); the client repositories parse their copy
of the same fixtures with their real parsers. Values (ids, timestamps) may
differ between runs; shapes may not.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.customers.identity import VerifiedCustomerIdentity
from app.db.base import Base
from app.db.session import Database
from app.main import create_app
from tests.conftest import FakeCustomerIdentityProvider, bearer, make_settings
from tests.disposable_db import assert_disposable
from tests.evidence_fakes import InMemoryEvidenceStorage, jpeg_bytes
from tests.production_auth import create_production_app
from tests.test_e2e_booking_lifecycle import (
    API, BOOKING, CUSTOMER, LAT, LNG, OPS, OTHER_CUSTOMER, OTHER_WORKER, OTHER_WORKER_ID, QUALITY, SERVICE_AT,
    TERRITORY, WORKER, WORKER_ID, Clock, _prepare_operations, _schema,
)

FIXTURES = Path(__file__).parent / "fixtures"

# Which client repository parses which fixtures (by name prefix).
CLIENT_PREFIXES: dict[str, tuple[str, ...]] = {
    "customer": ("customer.", "error."),
    "worker": ("worker.", "error."),
    "admin": ("ops.", "quality.", "error."),
}


class Recorder:
    def __init__(self, api: TestClient) -> None:
        self.api = api
        self.payloads: dict[str, Any] = {}

    def request(self, name: str, body: Any) -> Any:
        self.payloads[f"{name}.request"] = body
        return body

    def call(self, name: str, method: str, path: str, headers: dict[str, str], *, json: Any = None,
             expect: int = 200) -> Any:
        if json is not None and f"{name}.request" not in self.payloads:
            self.request(name, json)
        response = self.api.request(method, f"{API}{path}" if path != "/health" else path, headers=headers,
                                    json=json)
        assert response.status_code == expect, f"{name}: {method} {path} -> {response.status_code} {response.text}"
        body = response.json()
        self.payloads[f"{name}.response"] = body
        return body


# Instant Cycle 2 (Migration Batch A): the same backend and database with the
# Cycle 2 flags on (mock payment provider, PROVISIONAL placeholder prices; no
# real provider, credential or price). Recorded AFTER everything else, so
# every earlier fixture is exactly as before.
CYCLE2_FLAGS: dict[str, object] = {
    "bathroom_cleaning_customer_enabled": True, "instant_pricing_enabled": True,
    "instant_payments_enabled": True, "instant_cancellation_enabled": True,
}


@contextmanager
def cycle2_api(database: Database, clock: Clock) -> Iterator[TestClient]:
    app = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000", **CYCLE2_FLAGS),
                     database=database, auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: clock.now
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@contextmanager
def scenario_api(database: Database, clock: Clock,
                 storage: InMemoryEvidenceStorage | None = None) -> Iterator[TestClient]:
    """Phase 2.5D: with the TEST-ONLY in-memory evidence storage (the
    evidence upload routes answer 503 without a storage provider)."""
    # Phase 2.8C: a TEST Operations contact (not a real number), so the contract records a configured contact.
    app = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000"), database=database,
                     auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider(), evidence_storage=storage)
    app.dependency_overrides[get_now] = lambda: clock.now
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


# Firebase customer identities for the session contract (Module 55E-2), verified by
# the fake provider the backend's own session tests use: two different UIDs whose
# verified tokens carry the same phone.
FIREBASE_PHONE = "+919800000101"
FIREBASE_TOKENS: dict[str, object] = {
    "firebase-token-a": VerifiedCustomerIdentity(provider="firebase", subject="uid-contract-a",
                                                 phone_number=FIREBASE_PHONE),
    "firebase-token-b": VerifiedCustomerIdentity(provider="firebase", subject="uid-contract-b",
                                                 phone_number=FIREBASE_PHONE),
}


@contextmanager
def firebase_api(database: Database) -> Iterator[TestClient]:
    """The same backend and database, configured as production customer sign-in
    is (`CUSTOMER_AUTH_PROVIDER=firebase`), with the fake verifying provider."""
    app = create_production_app(database, settings={"firebase_project_id": "ecohomely-contract"},
                                customer_identity_provider=FakeCustomerIdentityProvider(dict(FIREBASE_TOKENS)))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _booking(rec: Recorder, key: str, name: str | None = None) -> str:
    headers = {**CUSTOMER, "Idempotency-Key": key}
    if name is None:
        response = rec.api.post(f"{API}/customer/jobs", headers=headers, json=BOOKING)
        assert response.status_code == 201, response.text
        return str(response.json()["id"])
    return str(rec.call(name, "POST", "/customer/jobs", headers, json=BOOKING, expect=201)["id"])


def _ready(rec: Recorder, job_id: str) -> None:
    assert rec.api.put(f"{API}/dev/operations/jobs/{job_id}/territory", headers=OPS,
                       json={"territory_id": TERRITORY}).status_code == 200
    assert rec.api.post(f"{API}/dev/operations/jobs/{job_id}/validate", headers=OPS).status_code == 200


def _evidence_uploads(rec: Recorder, api: TestClient, clock: Clock, storage: InMemoryEvidenceStorage) -> None:
    """Phase 2.5D: the Worker App's photo upload flow on a fourth job, worked
    by the second worker: intent → signed PUT (to the storage double) →
    completion, a rejected photo, a completion before the bytes arrived, the
    upload list, and the submission by upload ids."""
    clock.now = SERVICE_AT - timedelta(days=1)
    job_id = _booking(rec, "contract-booking-0004")
    _ready(rec, job_id)
    offer = api.post(f"{API}/dev/dispatch/jobs/{job_id}/offer", headers=OPS,
                     json={"valid_for_minutes": 30, "worker_id": OTHER_WORKER_ID})
    assert offer.status_code == 200, offer.text
    assert api.post(f"{API}/worker/offers/{offer.json()['offer']['id']}/accept", headers=OTHER_WORKER).status_code == 200
    clock.now = SERVICE_AT
    jobs = f"/worker/jobs/{job_id}"
    for action, body in (("start-journey", None), ("arrive", {"latitude": LAT, "longitude": LNG,
                                                              "accuracy_meters": 10.0}),
                         ("confirm-scope", None), ("start", None)):
        response = api.post(f"{API}{jobs}/{action}", headers=OTHER_WORKER, json=body)
        assert response.status_code == 200, f"{action}: {response.text}"

    def upload(name: str | None, type_: str, cid: str, data: bytes, *, put: bool = True) -> dict[str, Any]:
        body = {"client_upload_id": cid, "type": type_, "content_type": "image/jpeg", "size_bytes": len(data)}
        if name:
            created = rec.call(f"{name}_intent", "POST", f"{jobs}/evidence/uploads", OTHER_WORKER, json=body,
                               expect=201)
        else:
            created = api.post(f"{API}{jobs}/evidence/uploads", headers=OTHER_WORKER, json=body).json()
        if put:
            storage.client_put(created["upload_request"], data, now=clock.now)
        return created

    before = upload("worker.evidence_upload", "before", "contract-upload-before", jpeg_bytes(color=(10, 20, 30)))
    rec.call("worker.evidence_upload_complete", "POST",
             f"{jobs}/evidence/uploads/{before['upload']['id']}/complete", OTHER_WORKER)
    after = upload(None, "after", "contract-upload-after", jpeg_bytes(color=(200, 210, 220)))
    assert api.post(f"{API}{jobs}/evidence/uploads/{after['upload']['id']}/complete",
                    headers=OTHER_WORKER).json()["upload"]["status"] == "verified"
    small = upload(None, "after", "contract-upload-small", jpeg_bytes((100, 100)))
    rec.call("worker.evidence_upload_rejected", "POST",
             f"{jobs}/evidence/uploads/{small['upload']['id']}/complete", OTHER_WORKER)
    missing = upload(None, "other", "contract-upload-missing", jpeg_bytes(), put=False)
    rec.call("worker.evidence_upload_not_found", "POST",
             f"{jobs}/evidence/uploads/{missing['upload']['id']}/complete", OTHER_WORKER, expect=409)
    rec.call("worker.evidence_uploads", "GET", f"{jobs}/evidence/uploads", OTHER_WORKER)

    checklist = api.get(f"{API}{jobs}/checklist", headers=OTHER_WORKER).json()
    assert api.post(f"{API}{jobs}/checklist", headers=OTHER_WORKER, json={"items": [
        {"item_id": item["id"], "completed": True} for item in checklist["items"]]}).status_code == 200
    submitted = rec.call("worker.evidence_submit_uploads", "POST", f"{jobs}/evidence", OTHER_WORKER, json={"items": [
        {"type": "before", "upload_id": before["upload"]["id"]},
        {"type": "after", "upload_id": after["upload"]["id"]}]})

    # Management App: once the customer confirms, a Quality Reviewer opens a
    # stored photo through a short-lived signed link.
    assert api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER,
                    json={"decision": "confirmed"}).status_code == 200
    rec.call("quality.evidence_access", "POST",
             f"/dev/quality/jobs/{job_id}/evidence/{submitted['evidence'][0]['id']}/access", QUALITY)


CYCLE2_NOW = datetime(2030, 1, 10, 3, 0, tzinfo=UTC)  # 08:30 IST
CYCLE2_AT = "2030-01-11T10:00:00+05:30"
CYCLE2_PACKAGE: dict[str, Any] = {
    "service_id": "bathroom cleaning", "package_id": "bathroom-full-deep", "quantity": 1, "scheduled_at": CYCLE2_AT,
    "address": "12 CMH Road", "area": "Indiranagar", "latitude": LAT, "longitude": LNG,
}


def _cycle2_dispatched(rec: Recorder, key: str, accept: bool) -> tuple[str, str]:
    """A four-service booking (no price) taken to an offer for the contract
    worker (and accepted). Payments apply to priced package bookings only,
    and a package booking cannot be validated by Operations yet
    (`service_unknown`: Bathroom Cleaning has no Ops/Worker support)."""
    api = rec.api
    response = api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": key},
                        json={**BOOKING, "scheduled_at": CYCLE2_AT})
    assert response.status_code == 201, response.text
    job_id = str(response.json()["id"])
    _ready(rec, job_id)
    offer = api.post(f"{API}/dev/dispatch/jobs/{job_id}/offer", headers=OPS,
                     json={"valid_for_minutes": 30, "worker_id": WORKER_ID})
    assert offer.status_code in (200, 201), offer.text
    offer_id = str(offer.json()["offer"]["id"])
    if accept:
        accepted = api.post(f"{API}/worker/offers/{offer_id}/accept", headers=WORKER)
        assert accepted.status_code == 200, accepted.text
    return job_id, offer_id


def expire_unpaid(database: Database) -> Any:
    """The `expire-unpaid` run (mock provider) for the contract's clock."""
    def run(now: datetime) -> None:
        from app.payments.ops import run_expire_unpaid
        from app.payments.provider import MockPaymentProvider

        code, report = run_expire_unpaid(database, MockPaymentProvider(), batch=50, max_minutes=1, clock=lambda: now)
        assert code == 0, report
    return run


def run_cycle2(api: TestClient, clock: Clock, payloads: dict[str, Any], expire: Any) -> None:
    """Instant Cycle 2 contract: frozen price, payment (mock provider),
    refunds, job status v2 and cancellation."""
    from app.payments.provider import mock_payment_signature

    rec = Recorder(api)
    rec.payloads = payloads
    clock.now = CYCLE2_NOW
    if api.put(f"{API}/worker/availability", headers=WORKER, json={"status": "available"}).status_code != 200:
        raise AssertionError("contract worker availability")

    # --- Customer App: a priced package booking awaiting payment, paid by checkout ---
    created = rec.call("customer.create_job_payment", "POST", "/customer/jobs",
                       {**CUSTOMER, "Idempotency-Key": "contract-cycle2-0001"}, json=CYCLE2_PACKAGE, expect=201)
    job_id, order_id = created["id"], created["payment"]["provider_order_id"]
    rec.call("customer.job_payment_pending", "GET", f"/customer/jobs/{job_id}", CUSTOMER)
    rec.call("customer.payment", "GET", f"/customer/jobs/{job_id}/payment", CUSTOMER)
    rec.call("error.payment_signature_invalid", "POST", f"/customer/jobs/{job_id}/payment/verify", CUSTOMER,
             json={"provider_order_id": order_id, "provider_payment_id": "pay_contract_1", "signature": "0" * 64},
             expect=422)
    rec.call("customer.payment_verify", "POST", f"/customer/jobs/{job_id}/payment/verify", CUSTOMER, json={
        "provider_order_id": order_id, "provider_payment_id": "pay_contract_1",
        "signature": mock_payment_signature(order_id, "pay_contract_1")})
    rec.call("customer.payment_paid", "GET", f"/customer/jobs/{job_id}/payment", CUSTOMER)
    rec.call("customer.timeline_paid", "GET", f"/customer/jobs/{job_id}/timeline", CUSTOMER)

    # --- Management App: the payment, a partial goodwill refund, the jobs list ---
    payment = rec.call("ops.job_payment", "GET", f"/dev/operations/jobs/{job_id}/payment", OPS)
    rec.call("ops.payments", "GET", f"/dev/operations/payments?job_id={job_id}", OPS)
    rec.call("ops.refund", "POST", f"/dev/operations/payments/{payment['id']}/refunds",
             {**OPS, "Idempotency-Key": "contract-refund-0001"}, json={"amount_minor": 10000, "reason": "goodwill"},
             expect=201)
    rec.call("ops.payment", "GET", f"/dev/operations/payments/{payment['id']}", OPS)

    # --- Customer App: cancellation terms and cancel (refund of the rest; no fee is active) ---
    rec.call("customer.cancellation_terms", "GET", f"/customer/jobs/{job_id}/cancellation", CUSTOMER)
    rec.call("customer.cancel", "POST", f"/customer/jobs/{job_id}/cancel", CUSTOMER,
             json={"reason": "change_of_plans"})
    rec.call("customer.cancellation_terms_cancelled", "GET", f"/customer/jobs/{job_id}/cancellation", CUSTOMER)
    rec.call("ops.job_cancelled_by_customer", "GET", f"/dev/operations/jobs/{job_id}", OPS)

    # --- Owner decisions: confirmed capture only; unpaid bookings expire (15 min) ---
    unpaid = api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "contract-cycle2-0005"},
                      json={**CYCLE2_PACKAGE, "quantity": 1})
    assert unpaid.status_code == 201, unpaid.text
    unpaid_id, unpaid_order = unpaid.json()["id"], unpaid.json()["payment"]["provider_order_id"]
    # A valid signature the provider doesn't (yet) report captured: the booking waits.
    rec.call("customer.payment_verify_capture_pending", "POST", f"/customer/jobs/{unpaid_id}/payment/verify",
             CUSTOMER, json={"provider_order_id": unpaid_order, "provider_payment_id": "pay_authorized_contract",
                             "signature": mock_payment_signature(unpaid_order, "pay_authorized_contract")})
    clock.now = CYCLE2_NOW + timedelta(minutes=15)
    expire(clock.now)
    rec.call("customer.job_payment_expired", "GET", f"/customer/jobs/{unpaid_id}", CUSTOMER)
    rec.call("customer.payment_expired", "GET", f"/customer/jobs/{unpaid_id}/payment", CUSTOMER)

    # --- Worker App: an offer withdrawn by an Operations cancellation ---
    offered_job, offer_id = _cycle2_dispatched(rec, "contract-cycle2-0002", accept=False)
    rec.call("ops.cancel", "POST", f"/dev/operations/jobs/{offered_job}/cancel", OPS,
             json={"reason": "no_professional_available"})
    rec.call("worker.offer_cancelled", "GET", f"/worker/offers/{offer_id}", WORKER)

    # --- Worker App: an accepted job cancelled by Operations ---
    accepted_job, _ = _cycle2_dispatched(rec, "contract-cycle2-0003", accept=True)
    api.post(f"{API}/dev/operations/jobs/{accepted_job}/cancel", headers=OPS, json={"reason": "customer_request"})
    rec.call("worker.job_cancelled", "GET", f"/worker/jobs/{accepted_job}", WORKER)
    rec.call("error.job_cancelled_conflict", "POST", f"/worker/jobs/{accepted_job}/start-journey", WORKER,
             expect=409)

    # --- No-show: on the way, the customer is absent (Operations-confirmed) ---
    missed_job, _ = _cycle2_dispatched(rec, "contract-cycle2-0004", accept=True)
    clock.now = datetime(2030, 1, 11, 4, 0, tzinfo=UTC)  # 09:30 IST, the visit day
    started = api.post(f"{API}/worker/jobs/{missed_job}/start-journey", headers=WORKER)
    assert started.status_code == 200, started.text
    rec.call("error.cancel_service_started", "POST", f"/customer/jobs/{missed_job}/cancel", CUSTOMER,
             json={"reason": "other"}, expect=409)
    rec.call("ops.no_show", "POST", f"/dev/operations/jobs/{missed_job}/no-show", OPS)
    rec.call("worker.job_no_show", "GET", f"/worker/jobs/{missed_job}", WORKER)
    rec.call("customer.job_missed", "GET", f"/customer/jobs/{missed_job}", CUSTOMER)
    rec.call("ops.jobs_cancelled", "GET", "/dev/operations/jobs?status=cancelled", OPS)

    # --- Management App: workforce and catalog reads (Owner-approved Admin endpoints) ---
    rec.call("ops.workers", "GET", "/dev/operations/workers?limit=5", OPS)
    rec.call("ops.worker", "GET", f"/dev/operations/workers/{WORKER_ID}", OPS)
    closed = api.put(f"{API}/dev/operations/territories/terr-contract-closed", headers=OPS,
                     json={"name": "Closed Area", "code": "CLOSED", "active": False})
    assert closed.status_code == 200, closed.text
    rec.call("ops.territories_all", "GET", "/dev/operations/territories?include_inactive=true", OPS)
    rec.call("ops.catalog", "GET", "/dev/operations/catalog", OPS)


# Instant Cycle 3 (docs/instant_cycle3_contract.md): every Cycle 3 flag on,
# mock push provider (nothing is sent). Recorded AFTER Cycle 2, so every
# earlier fixture is exactly as before. Fixture names carry `cycle3_`.
CYCLE3_FLAGS: dict[str, object] = {
    "instant_otp_enabled": True, "instant_notifications_enabled": True, "instant_extra_work_enabled": True,
    "instant_auto_dispatch_enabled": True, "instant_worker_onboarding_enabled": True,
    "instant_operations_alerts_enabled": True,
}
APPLICANT = bearer("dev-applicant:uid-contract-applicant:+919800000999")


@contextmanager
def cycle3_api(database: Database, clock: Clock) -> Iterator[TestClient]:
    app = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000", **CYCLE3_FLAGS),
                     database=database, auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: clock.now
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def run_cycle3(api: TestClient, clock: Clock, payloads: dict[str, Any], database: Database) -> None:
    """Instant Cycle 3 contract: OTP, devices and notification feeds, extra
    work, automated dispatch, onboarding / KYC and Operations alerts."""
    from app.autodispatch.ops import run_auto_dispatch
    from app.notifications.ops import run_deliver
    from app.notifications.provider import MockPushProvider

    rec = Recorder(api)
    rec.payloads = payloads
    clock.now = CYCLE2_NOW + timedelta(hours=1)
    rec.call("customer.cycle3_device", "PUT", "/customer/devices", CUSTOMER,
             json={"token": "contract-customer-fcm-token", "platform": "android"})
    rec.call("worker.cycle3_device", "PUT", "/worker/devices", WORKER,
             json={"token": "contract-worker-fcm-token", "platform": "android"})

    job_id, _offer = _cycle2_dispatched(rec, "contract-cycle3-0001", accept=True)
    jobs = f"/worker/jobs/{job_id}"
    clock.now = datetime(2030, 1, 11, 4, 0, tzinfo=UTC)  # the visit day
    for action, body in (("start-journey", None), ("arrive", {"latitude": LAT, "longitude": LNG,
                                                               "accuracy_meters": 10})):
        moved = api.post(f"{API}{jobs}/{action}", headers=WORKER, json=body)
        assert moved.status_code == 200, moved.text

    # --- OTP: the start code gates confirm-scope ---
    rec.call("error.cycle3_otp_required", "POST", f"{jobs}/confirm-scope", WORKER, expect=409)
    rec.call("customer.cycle3_otp_state", "GET", f"/customer/jobs/{job_id}/otp", CUSTOMER)
    issued = rec.call("customer.cycle3_otp_issue", "POST", f"/customer/jobs/{job_id}/otp", CUSTOMER,
                      json={"purpose": "start"}, expect=201)
    wrong = "000000" if issued["code"] != "000000" else "111111"
    rec.call("error.cycle3_otp_invalid", "POST", f"{jobs}/otp/verify", WORKER,
             json={"purpose": "start", "code": wrong}, expect=422)
    rec.payloads.pop("error.cycle3_otp_invalid.request")
    rec.call("worker.cycle3_otp_verify", "POST", f"{jobs}/otp/verify", WORKER,
             json={"purpose": "start", "code": issued["code"]})
    rec.call("customer.cycle3_otp_state_verified", "GET", f"/customer/jobs/{job_id}/otp", CUSTOMER)
    for action in ("confirm-scope", "start"):
        moved = api.post(f"{API}{jobs}/{action}", headers=WORKER)
        assert moved.status_code == 200, moved.text

    # --- Extra work: priced proposal, customer approval (never charged) ---
    item = rec.call("worker.cycle3_extra_work_propose", "POST", f"{jobs}/extra-work",
                    {**WORKER, "Idempotency-Key": "contract-xw-0001"},
                    json={"title": "Balcony cleaning", "description": "The customer asked for the balcony too.",
                          "amount_minor": 50000}, expect=201)
    rec.call("error.cycle3_extra_work_pending", "POST", f"{jobs}/extra-work",
             {**WORKER, "Idempotency-Key": "contract-xw-0002"},
             json={"title": "Window cleaning", "description": "Also the windows.", "amount_minor": 20000}, expect=409)
    rec.payloads.pop("error.cycle3_extra_work_pending.request")
    rec.call("customer.cycle3_extra_work", "GET", f"/customer/jobs/{job_id}/extra-work", CUSTOMER)
    rec.call("customer.cycle3_extra_work_decision", "POST",
             f"/customer/jobs/{job_id}/extra-work/{item['id']}/decision", CUSTOMER, json={"decision": "approved"})
    rec.call("worker.cycle3_extra_work", "GET", f"{jobs}/extra-work", WORKER)
    rec.call("ops.cycle3_extra_work", "GET", "/dev/operations/extra-work", OPS)
    rec.call("ops.cycle3_extra_work_item", "GET", f"/dev/operations/extra-work/{item['id']}", OPS)

    # --- OTP: the completion code ---
    completion = api.post(f"{API}/customer/jobs/{job_id}/otp", headers=CUSTOMER, json={"purpose": "completion"})
    assert completion.status_code == 201, completion.text
    verified = api.post(f"{API}{jobs}/otp/verify", headers=WORKER,
                        json={"purpose": "completion", "code": completion.json()["code"]})
    assert verified.status_code == 200, verified.text

    # --- Notifications: mock delivery (simulated, never sent), feeds, read ---
    code, report = run_deliver(database, MockPushProvider(), batch=200, max_minutes=1, clock=lambda: clock.now)
    assert code == 0 and "sent" not in report["outcomes"], report
    feed = rec.call("customer.cycle3_notifications", "GET", "/customer/notifications?limit=5", CUSTOMER)
    rec.call("customer.cycle3_notification_read", "POST",
             f"/customer/notifications/{feed['items'][0]['id']}/read", CUSTOMER)
    rec.call("worker.cycle3_notifications", "GET", "/worker/notifications?limit=5", WORKER)

    # --- Automated dispatch: a ready job offered by the sweep ---
    auto = api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "contract-cycle3-0002"},
                    json={**BOOKING, "scheduled_at": "2030-01-12T10:00:00+05:30"})
    assert auto.status_code == 201, auto.text
    auto_id = str(auto.json()["id"])
    _ready(rec, auto_id)
    code, report = run_auto_dispatch(database, offer_ttl_minutes=10, max_attempts=5, batch=50, max_minutes=1,
                                     notifications=True, clock=lambda: clock.now)
    assert code == 0 and auto_id in report["offered"], report
    rec.call("ops.cycle3_dispatch_attempts", "GET", f"/dev/operations/dispatch-attempts?job_id={auto_id}", OPS)

    # --- Onboarding / KYC ---
    application = rec.call("worker.cycle3_application_create", "POST", "/worker/applications", APPLICANT,
                           json={"name": "Contract Applicant", "service_categories": ["cleaning"],
                                 "preferred_area": "Indiranagar"}, expect=201)
    for doc, last4 in (("aadhaar", "9012"), ("bank", "4321"), ("photo", None)):
        rec.call(f"worker.cycle3_application_document_{doc}", "PUT", f"/worker/applications/me/documents/{doc}",
                 APPLICANT, json={"number_last4": last4, "declaration": True} if last4 else {"declaration": True})
    rec.call("worker.cycle3_application", "GET", "/worker/applications/me", APPLICANT)
    base = f"/dev/operations/worker-applications/{application['id']}"
    rec.call("ops.cycle3_worker_applications", "GET", "/dev/operations/worker-applications?status=submitted", OPS)
    rec.call("ops.cycle3_worker_application_review", "POST", f"{base}/start-review", OPS)
    for doc in ("aadhaar", "bank", "photo"):
        rec.call("ops.cycle3_worker_application_document_decision", "POST", f"{base}/documents/{doc}/decision", OPS,
                 json={"decision": "verified"})
    rec.call("ops.cycle3_worker_application_decision", "POST", f"{base}/decision", OPS,
             json={"decision": "approved", "workforce_type": "vendor_worker"})
    rec.call("ops.cycle3_worker_application", "GET", base, OPS)

    # --- Operations alerts (computed) ---
    clock.now += timedelta(hours=2)
    rec.call("ops.cycle3_alerts", "GET", "/dev/operations/alerts", OPS)


# Instant Cycle 4: notification Ops view, Ops-controlled worker activation,
# scheduler monitoring and the alert board. Recorded AFTER Cycle 3, so every
# earlier fixture is exactly as before.
CYCLE4_FLAGS: dict[str, object] = {
    **CYCLE3_FLAGS, "instant_worker_activation_enabled": True, "instant_scheduler_enabled": True,
    "instant_alert_acks_enabled": True,
}
APPLICANT4 = bearer("dev-applicant:uid-contract-applicant4:+919800000998")


@contextmanager
def cycle4_api(database: Database, clock: Clock) -> Iterator[TestClient]:
    app = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000", **CYCLE4_FLAGS),
                     database=database, auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: clock.now
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def run_cycle4(api: TestClient, clock: Clock, payloads: dict[str, Any], database: Database) -> None:
    """Instant Cycle 4 contract (docs/instant_cycle4_contract.md)."""
    from app.scheduler.runner import Scheduler

    rec = Recorder(api)
    rec.payloads = payloads
    clock.now += timedelta(hours=1)

    # --- Devices: a refreshed FCM token replaces the old one (same endpoint) ---
    rec.call("customer.cycle4_device_refresh", "PUT", "/customer/devices", CUSTOMER,
             json={"token": "contract-customer-fcm-token-refreshed", "platform": "android"})

    # --- Scheduler: one tick of the delivery and offer-expiry tasks, then monitoring ---
    ran = Scheduler(database, make_settings(**CYCLE4_FLAGS), tasks=("offer_expiry", "deliver"),
                    clock=lambda: clock.now, instance_id="sch-contract").tick()
    assert set(ran) == {"offer_expiry", "deliver"}, ran
    rec.call("ops.cycle4_scheduler", "GET", "/dev/operations/scheduler", OPS)

    # --- Notifications: Ops delivery view (never a token) ---
    page = rec.call("ops.cycle4_notifications", "GET", "/dev/operations/notifications?status=simulated&limit=5", OPS)
    rec.call("ops.cycle4_notification", "GET", f"/dev/operations/notifications/{page['items'][0]['id']}", OPS)

    # --- Worker activation: approval creates an inactive worker; Ops activate it ---
    application = api.post(f"{API}/worker/applications", headers=APPLICANT4,
                           json={"name": "Contract Applicant Four", "service_categories": ["cleaning"],
                                 "preferred_area": "Indiranagar"})
    assert application.status_code == 201, application.text
    for doc, last4 in (("aadhaar", "9013"), ("bank", "4322"), ("photo", None)):
        moved = api.put(f"{API}/worker/applications/me/documents/{doc}", headers=APPLICANT4,
                        json={"number_last4": last4, "declaration": True} if last4 else {"declaration": True})
        assert moved.status_code == 200, moved.text
    base = f"{API}/dev/operations/worker-applications/{application.json()['id']}"
    assert api.post(f"{base}/start-review", headers=OPS).status_code == 200
    for doc in ("aadhaar", "bank", "photo"):
        assert api.post(f"{base}/documents/{doc}/decision", headers=OPS, json={"decision": "verified"}).status_code == 200
    approved = rec.call("ops.cycle4_worker_application_decision", "POST", base.removeprefix(API) + "/decision", OPS,
                        json={"decision": "approved", "workforce_type": "vendor_worker"})
    worker_id = str(approved["worker_id"])
    rec.call("worker.cycle4_application_status", "GET", "/worker/applications/me/status", APPLICANT4)
    rec.call("error.cycle4_worker_inactive", "GET", "/worker/me", bearer(f"dev:{worker_id}:vendor_worker"),
             expect=403)
    activation = f"/dev/operations/workers/{worker_id}/activation"
    rec.call("ops.cycle4_worker_activation", "GET", activation, OPS)
    rec.call("ops.cycle4_worker_activate", "POST", activation, OPS, json={"active": True})
    rec.call("worker.cycle4_application_status_active", "GET", "/worker/applications/me/status", APPLICANT4)
    rec.call("error.cycle4_reason_required", "POST", activation, OPS, json={"active": False}, expect=422)
    rec.payloads.pop("error.cycle4_reason_required.request")
    rec.call("ops.cycle4_worker_deactivate", "POST", activation, OPS,
             json={"active": False, "reason": "Contract: documents expired"})
    rec.call("ops.cycle4_worker_onboarding", "GET", f"/dev/operations/workers/{worker_id}/onboarding", OPS)
    rec.call("error.cycle4_worker_has_open_jobs", "POST", f"/dev/operations/workers/{WORKER_ID}/activation", OPS,
             json={"active": False, "reason": "Contract: holds open jobs"}, expect=409)
    rec.payloads.pop("error.cycle4_worker_has_open_jobs.request")

    # --- Alert board: acknowledge one alert ---
    board = rec.call("ops.cycle4_alert_board", "GET", "/dev/operations/alert-board", OPS)
    key = board["items"][0]["key"]
    rec.call("ops.cycle4_alert_acknowledge", "POST", "/dev/operations/alert-board/acknowledgements", OPS,
             json={"key": key, "note": "Contract: looking into it"}, expect=201)
    rec.call("error.cycle4_alert_not_active", "POST", "/dev/operations/alert-board/acknowledgements", OPS,
             json={"key": "nope:-:2030-01-01T00:00:00+00:00"}, expect=404)
    rec.payloads.pop("error.cycle4_alert_not_active.request")


def run_scenario(api: TestClient, clock: Clock, fb_api: TestClient,
                 storage: InMemoryEvidenceStorage | None = None) -> dict[str, Any]:
    rec = Recorder(api)
    rec.call("ops.health", "GET", "/health", {})

    # --- Customer App ---
    rec.call("customer.session", "POST", "/customer/session", CUSTOMER, json={})
    rec.call("customer.catalog", "GET", "/customer/catalog", CUSTOMER)
    job_id = _booking(rec, "contract-booking-0001", "customer.create_job")
    rec.call("customer.job_requested", "GET", f"/customer/jobs/{job_id}", CUSTOMER)

    # --- Operations ---
    _prepare_operations(api)
    rec.call("ops.territories", "GET", "/dev/operations/territories", OPS)
    rec.call("error.conflict_validation_failures", "POST", f"/dev/operations/jobs/{job_id}/validate", OPS,
             expect=409)
    rec.call("ops.job_territory", "PUT", f"/dev/operations/jobs/{job_id}/territory", OPS,
             json={"territory_id": TERRITORY})
    rec.call("ops.validate", "POST", f"/dev/operations/jobs/{job_id}/validate", OPS)
    rec.call("ops.jobs", "GET", "/dev/operations/jobs?status=ready_for_dispatch", OPS)
    rec.call("ops.dispatch_context", "GET", f"/dev/operations/jobs/{job_id}/dispatch-context", OPS)
    # A named worker keeps the lifecycle deterministic; the Management App's
    # own dispatch body (top-ranked candidate) is recorded on the third job.
    offer_id = api.post(f"{API}/dev/dispatch/jobs/{job_id}/offer", headers=OPS,
                        json={"valid_for_minutes": 30, "worker_id": WORKER_ID}).json()["offer"]["id"]

    # --- Worker App: profile and setup reads ---
    for name, path in (("me", "/worker/me"), ("availability", "/worker/availability"),
                       ("capacity", "/worker/capacity"), ("skills", "/worker/skills"),
                       ("qualifications", "/worker/qualifications"), ("eligibility", "/worker/eligibility"),
                       ("service_eligibility", "/worker/eligibility/cleaning"),
                       ("territories", "/worker/territories"), ("schedule", "/worker/schedule")):
        rec.call(f"worker.{name}", "GET", path, WORKER)

    # --- Worker App: offer and execution ---
    rec.call("worker.offers", "GET", "/worker/offers", WORKER)
    rec.call("worker.offer", "GET", f"/worker/offers/{offer_id}", WORKER)
    rec.call("worker.offer_accept", "POST", f"/worker/offers/{offer_id}/accept", WORKER)
    jobs = f"/worker/jobs/{job_id}"
    rec.call("worker.job_accepted", "GET", jobs, WORKER)
    rec.call("customer.job_accepted", "GET", f"/customer/jobs/{job_id}", CUSTOMER)
    clock.now = SERVICE_AT
    rec.call("worker.start_journey", "POST", f"{jobs}/start-journey", WORKER)
    rec.call("worker.arrive", "POST", f"{jobs}/arrive", WORKER,
             json={"latitude": LAT, "longitude": LNG, "accuracy_meters": 12.5})
    rec.call("worker.confirm_scope", "POST", f"{jobs}/confirm-scope", WORKER)
    rec.call("worker.start", "POST", f"{jobs}/start", WORKER)

    # --- Phase 2.8C: an incident on the job in progress (Worker App report, Management App queue) ---
    rec.call("worker.incident_contact", "GET", "/worker/incident-contact", WORKER)
    incident = rec.call("worker.incident_report", "POST", "/worker/incidents",
                        {**WORKER, "Idempotency-Key": "contract-incident-0001"},
                        json={"job_id": job_id, "incident_type": "safety_hazard", "severity": "high",
                              "title": "Exposed wiring", "description": "A loose socket near the sink."},
                        expect=201)["id"]
    rec.call("worker.incident_note", "POST", f"/worker/incidents/{incident}/notes",
             {**WORKER, "Idempotency-Key": "contract-incident-note-0001"},
             json={"body": "I switched off the bathroom circuit."}, expect=201)
    rec.call("ops.incidents", "GET", "/dev/operations/incidents?limit=50&offset=0", OPS)
    rec.call("ops.incident_note", "POST", f"/dev/operations/incidents/{incident}/notes",
             {**OPS, "Idempotency-Key": "contract-incident-note-0002"},
             json={"body": "Called the worker; the customer was informed."}, expect=201)
    rec.call("ops.incident_status", "POST", f"/dev/operations/incidents/{incident}/status", OPS,
             json={"to_status": "acknowledged", "reason": "Called the worker."})
    rec.call("ops.incident", "GET", f"/dev/operations/incidents/{incident}", OPS)
    rec.call("worker.incidents", "GET", "/worker/incidents?limit=50&offset=0", WORKER)
    rec.call("worker.incident", "GET", f"/worker/incidents/{incident}", WORKER)

    # --- Phase 2.8D: a scope change on the job in progress (Worker request, Operations decision) ---
    change = rec.call("worker.scope_change_request", "POST", f"{jobs}/scope-changes",
                      {**WORKER, "Idempotency-Key": "contract-scope-change-0001"},
                      json={"change_type": "additional_service", "priority": "medium",
                            "title": "Balcony cleaning", "description": "The customer asked for the balcony too.",
                            "requested_scope": "Clean the balcony.", "requested_quantity": 1},
                      expect=201)["id"]
    rec.call("worker.job_scope_changes", "GET", f"{jobs}/scope-changes?limit=50&offset=0", WORKER)
    rec.call("ops.scope_changes", "GET", "/dev/operations/scope-changes?limit=50&offset=0", OPS)
    rec.call("ops.scope_change_decision", "POST", f"/dev/operations/scope-changes/{change}/decision", OPS,
             json={"decision": "rejected", "reason": "Not part of this booking; book it separately."})
    rec.call("ops.scope_change", "GET", f"/dev/operations/scope-changes/{change}", OPS)
    rec.call("worker.scope_changes", "GET", "/worker/scope-changes?limit=50&offset=0", WORKER)
    rec.call("worker.scope_change", "GET", f"/worker/scope-changes/{change}", WORKER)
    rec.call("customer.completion_none", "GET", f"/customer/jobs/{job_id}/completion", CUSTOMER)
    clock.now = SERVICE_AT + timedelta(minutes=100)
    checklist = rec.call("worker.checklist", "GET", f"{jobs}/checklist", WORKER)
    rec.call("worker.checklist_submit", "POST", f"{jobs}/checklist", WORKER, json={"items": [
        {"item_id": item["id"], "completed": True, "notes": "Done."} for item in checklist["items"]]})
    rec.call("worker.evidence_submit", "POST", f"{jobs}/evidence", WORKER, json={"items": [
        {"type": "before", "reference": "mock://before-1", "captured_at": "2030-01-03T04:31:00Z"},
        {"type": "after", "reference": "mock://after-1", "note": "Kitchen done."}]})
    rec.call("worker.evidence", "GET", f"{jobs}/evidence", WORKER)
    rec.call("worker.customer_confirmation_pending", "GET", f"{jobs}/customer-confirmation", WORKER)

    # --- Customer App: completion, "Report an issue" (decline), then confirmation ---
    rec.call("customer.completion_decidable", "GET", f"/customer/jobs/{job_id}/completion", CUSTOMER)
    # A decline is recorded and the job stays EVIDENCE_SUBMITTED, still decidable
    # (`record_customer_decision`), so the same booking is then confirmed.
    rec.call("customer.decline", "POST", f"/customer/jobs/{job_id}/confirmation", CUSTOMER,
             json={"decision": "declined", "reason": "The bathroom mirror was not cleaned."})
    rec.call("customer.completion_declined", "GET", f"/customer/jobs/{job_id}/completion", CUSTOMER)
    rec.call("customer.confirmation", "POST", f"/customer/jobs/{job_id}/confirmation", CUSTOMER,
             json={"decision": "confirmed"})
    rec.call("worker.customer_confirmation_confirmed", "GET", f"{jobs}/customer-confirmation", WORKER)
    rec.call("worker.quality_review_pending", "GET", f"{jobs}/quality-review", WORKER)

    # --- Management App: the Quality Reviewer's queue and review packet ---
    rec.call("quality.queue", "GET", "/dev/quality/jobs?limit=25&offset=0", QUALITY)
    rec.call("quality.packet", "GET", f"/dev/quality/jobs/{job_id}", QUALITY)

    # --- Quality (dev decision route the Worker App's simulator uses) ---
    rec.call("worker.dev_quality_review", "POST", f"/dev/quality/jobs/{job_id}/review", QUALITY,
             json={"result": "passed"})
    rec.call("worker.quality_review_passed", "GET", f"{jobs}/quality-review", WORKER)
    rec.call("worker.job_completed", "GET", jobs, WORKER)
    rec.call("worker.jobs", "GET", "/worker/jobs", WORKER)
    rec.call("worker.events", "GET", f"{jobs}/events", WORKER)
    rec.call("customer.job_completed", "GET", f"/customer/jobs/{job_id}", CUSTOMER)
    rec.call("customer.jobs", "GET", "/customer/jobs?limit=20&offset=0", CUSTOMER)
    rec.call("customer.timeline", "GET", f"/customer/jobs/{job_id}/timeline", CUSTOMER)
    rec.call("ops.job", "GET", f"/dev/operations/jobs/{job_id}", OPS)
    rec.call("ops.events", "GET", f"/dev/operations/jobs/{job_id}/events", OPS)

    # --- Rejections: by the worker, then by operations ---
    clock.now = SERVICE_AT - timedelta(days=1)
    second = _booking(rec, "contract-booking-0002")
    _ready(rec, second)
    first_offer = api.post(f"{API}/dev/dispatch/jobs/{second}/offer", headers=OPS,
                           json={"valid_for_minutes": 30, "worker_id": OTHER_WORKER_ID}).json()["offer"]["id"]
    rec.call("worker.offer_reject", "POST", f"/worker/offers/{first_offer}/reject", OTHER_WORKER,
             json={"reason": "Too far today."})
    ops_offer = api.post(f"{API}/dev/dispatch/jobs/{second}/offer", headers=OPS,
                         json={"valid_for_minutes": 30, "worker_id": WORKER_ID}).json()["offer"]["id"]
    rec.call("ops.offer", "GET", f"/dev/operations/offers/{ops_offer}", OPS)
    rec.call("ops.offer_reject", "POST", f"/dev/operations/offers/{ops_offer}/reject", OPS,
             json={"reason": "Customer asked for a different time."})

    # --- Expiry by operations (a third job: a worker is never re-offered a job, `previously_offered`) ---
    third = _booking(rec, "contract-booking-0003")
    _ready(rec, third)
    # Exactly the Management App's dispatch body: no worker, optional workforce filter.
    late = rec.call("ops.dispatch", "POST", f"/dev/dispatch/jobs/{third}/offer", OPS,
                    json={"valid_for_minutes": 1, "workforce_type": "employee"})["offer"]["id"]
    clock.now = clock.now + timedelta(minutes=2)
    rec.call("ops.offer_expire", "POST", f"/dev/operations/offers/{late}/expire", OPS)
    rec.call("ops.offers", "GET", "/dev/operations/offers", OPS)

    if storage is not None:
        _evidence_uploads(rec, api, clock, storage)

    # --- Worker App: training. An existing OPTIONAL catalog course (no effect on the
    # required-training eligibility used above), assigned through the dev operations route.
    assignment = api.post(f"{API}/dev/operations/workers/{WORKER_ID}/training", headers=OPS,
                          json={"course_id": "course-chemical-safety"})
    assert assignment.status_code == 200, assignment.text
    assignment_id = assignment.json()["id"]
    training = f"/worker/training/{assignment_id}"
    rec.call("worker.training", "GET", "/worker/training", WORKER)
    rec.call("worker.training_assignment", "GET", training, WORKER)
    rec.call("worker.training_start", "POST", f"{training}/start", WORKER)
    rec.call("worker.training_progress", "PUT", f"{training}/progress", WORKER, json={"progress_percent": 60})
    # Completion requires all content (`progress_percent` 100, `training/service.complete`).
    assert api.put(f"{API}{training}/progress", headers=WORKER, json={"progress_percent": 100}).status_code == 200
    rec.call("worker.training_complete", "POST", f"{training}/complete", WORKER)

    # --- Worker App: availability update (after every dispatch above) ---
    rec.call("worker.availability_update", "PUT", "/worker/availability", WORKER,
             json={"status": "on_break", "reason": "Lunch break"})

    # --- Customer App, Firebase sign-in: a new account, then the same phone on another UID ---
    fb = Recorder(fb_api)
    fb.payloads = rec.payloads  # one recording, two backend configurations
    fb.call("error.name_required", "POST", "/customer/session", bearer("firebase-token-a"), json={},
            expect=422)
    fb.call("customer.session_created", "POST", "/customer/session", bearer("firebase-token-a"),
            json={"name": "Asha Rao"}, expect=201)
    fb.call("error.phone_in_use", "POST", "/customer/session", bearer("firebase-token-b"),
            json={"name": "Ravi Kumar"}, expect=409)

    # --- The shared error envelope ---
    rec.call("error.unauthorized", "GET", "/customer/jobs", {}, expect=401)
    rec.call("error.forbidden", "GET", f"/customer/jobs/{job_id}", OTHER_CUSTOMER, expect=403)
    rec.call("error.not_found", "GET", "/customer/jobs/no-such-job", CUSTOMER, expect=404)
    rec.call("error.validation", "POST", "/customer/jobs", {**CUSTOMER, "Idempotency-Key": "contract-bad-1"},
             json={**BOOKING, "estimated_duration_minutes": 5}, expect=422)
    rec.call("error.conflict", "POST", f"/customer/jobs/{job_id}/confirmation", CUSTOMER,
             json={"decision": "confirmed"}, expect=409)
    return rec.payloads


def record(database: Database) -> dict[str, Any]:
    """One full recorded run on [database] (its schema is recreated, so it
    must be disposable: `tests/disposable_db.py`, checked again before the drop)."""
    _schema(database)
    clock = Clock()
    storage = InMemoryEvidenceStorage()
    try:
        with scenario_api(database, clock, storage) as api, firebase_api(database) as fb_api:
            payloads = run_scenario(api, clock, fb_api, storage)
        with cycle2_api(database, clock) as api2:  # Instant Cycle 2, recorded last
            run_cycle2(api2, clock, payloads, expire_unpaid(database))
        with cycle3_api(database, clock) as api3:  # Instant Cycle 3, recorded after Cycle 2
            run_cycle3(api3, clock, payloads, database)
        with cycle4_api(database, clock) as api4:  # Instant Cycle 4, recorded after Cycle 3
            run_cycle4(api4, clock, payloads, database)
        return payloads
    finally:
        assert_disposable(database.engine)
        Base.metadata.drop_all(database.engine)


def shape(value: Any) -> Any:
    """A value's contract shape: field names, JSON types and nesting."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        # The distinct element shapes, independent of order (rows with equal
        # sort keys may come back in either order).
        distinct = {json.dumps(shape(item), sort_keys=True) for item in value}
        return ["list", *(json.loads(s) for s in sorted(distinct))]
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "str"
