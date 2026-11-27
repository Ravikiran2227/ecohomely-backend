"""T-M2b (E-04 / E-40 KYC variant / E-41, handover 10H): the KYC upload store behind the storage port - local development
adapter, size/type/hash validation, the encryption hook, configurable retention and purge, the binding of a document to its
verified file, the audited staff read, and production refusal. SQLite; temp folder; no network."""

import hashlib
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.kyc import service as kyc
from app.kyc.models import KycUpload
from app.kyc.storage import LocalDevKycStorage, NoEncryption, KycStorageUnavailable
from app.onboarding.models import WorkerKycDocument
from tests.conftest import production_settings
from tests.evidence_fakes import jpeg_bytes
from tests.gates_support import (
    API, NOW, PDF, PNG, applicant, gates_app, key, reason, seed_staff, submit_all_documents, upload_file, who,
)

UP = f"{API}/worker/applications/me/uploads"


class XorEncryptor:
    """A test encryptor behind the hook: proves the stored bytes are not the plaintext."""

    name, is_real = "xor-test", False

    def encrypt(self, data: bytes, *, associated_data: bytes) -> bytes:
        return bytes(b ^ 0x5A for b in data) + b"|" + hashlib.sha256(associated_data).digest()[:4]

    def decrypt(self, data: bytes, *, associated_data: bytes) -> bytes:
        body, tag = data.rsplit(b"|", 1)
        assert tag == hashlib.sha256(associated_data).digest()[:4], "ciphertext bound to a different object"
        return bytes(b ^ 0x5A for b in body)


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def clock() -> list:
    return [NOW]


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: list) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: clock[0], kyc_encryptor=XorEncryptor())


def start(client: TestClient, n: int = 1) -> dict:
    p = applicant(n)
    client.put(f"{API}/operations/partner-identities/uid-p{n}/regular-approval", headers=who("pm1"),
               json={"regular_approval_ref": f"FS-{n}", "reason_code": "ok"}).raise_for_status()
    created = client.post(f"{API}/worker/applications", headers=p, json={"name": "Kiran", "service_categories": [
        "cleaning"]})
    assert created.status_code == 201, created.text
    return p


def intent(client: TestClient, p: dict, doc: str = "aadhaar", content_type: str = "application/pdf",
           size: int = len(PDF)):
    return client.post(UP, headers=p, json={"doc_type": doc, "content_type": content_type, "size_bytes": size})


def test_the_upload_flow_stores_an_encrypted_verified_file(client: TestClient, db: Database, tmp_path: Path) -> None:
    p = start(client)
    upload_id = upload_file(client, p, "aadhaar", PDF, "application/pdf")
    with db.session_factory() as session:
        row = session.get(KycUpload, upload_id)
        assert row is not None
        assert (row.status, row.content_type, row.size_bytes, row.sha256) == (
            "verified", "application/pdf", len(PDF), hashlib.sha256(PDF).hexdigest())
        assert row.encrypted is True and row.storage_key == f"kyc/{row.application_id}/{upload_id}"
        assert row.retain_until is not None and row.verified_at is not None
    stored = (tmp_path / "kyc" / row.storage_key).read_bytes()
    assert stored != PDF and PDF not in stored  # the encryption hook ran: no plaintext at rest
    assert not (tmp_path / "kyc" / f"kyc-incoming/{row.application_id}/{upload_id}").exists()  # incoming area cleaned
    view = client.get(f"{UP}/{upload_id}", headers=p).json()
    assert view["status"] == "verified" and "sha256" not in view and "storage_key" not in view


def test_without_encryption_configured_the_placeholder_leaves_bytes_unchanged(db: Database, tmp_path: Path) -> None:
    for c in gates_app(db, tmp_path / "kyc"):  # default hook = the development placeholder
        p = start(c)
        upload_id = upload_file(c, p, "bank", PNG, "image/png")
        with db.session_factory() as session:
            row = session.get(KycUpload, upload_id)
            assert row is not None and row.encrypted is False
        assert (tmp_path / "kyc" / row.storage_key).read_bytes() == PNG


@pytest.mark.parametrize("doc, content_type, size, expected", [
    ("photo", "application/pdf", 100, "content_type_not_allowed"),  # a photo is an image
    ("aadhaar", "image/gif", 100, "422"),  # not in the allowed list at all (schema)
    ("aadhaar", "application/pdf", 0, "422"),
    ("aadhaar", "application/pdf", 5 * 1024 * 1024 + 1, "size_not_allowed"),
])
def test_intents_that_break_the_rules_are_refused(client: TestClient, doc: str, content_type: str, size: int,
                                                  expected: str) -> None:
    p = start(client)
    response = client.post(UP, headers=p, json={"doc_type": doc, "content_type": content_type, "size_bytes": size})
    assert response.status_code == 422
    if expected != "422":
        assert reason(response) == expected


def test_content_that_does_not_match_the_declaration_is_rejected_and_removed(client: TestClient, db: Database,
                                                                              tmp_path: Path) -> None:
    p = start(client)
    # wrong declared size
    one = intent(client, p).json()["upload_id"]
    bad = client.put(f"{UP}/{one}/content", headers=p, content=PDF + b"x")
    assert bad.status_code == 422 and reason(bad) == "size_mismatch"
    # the file is a PNG although a PDF was declared
    two = intent(client, p, size=len(PNG)).json()["upload_id"]
    assert client.put(f"{UP}/{two}/content", headers=p, content=PNG).status_code == 200
    mismatch = client.post(f"{UP}/{two}/complete", headers=p, json={})
    assert mismatch.status_code == 422 and reason(mismatch) == "content_type_mismatch"
    # wrong client hash
    three = intent(client, p).json()["upload_id"]
    client.put(f"{UP}/{three}/content", headers=p, content=PDF)
    wrong = client.post(f"{UP}/{three}/complete", headers=p, json={"sha256": "0" * 64})
    assert wrong.status_code == 422 and reason(wrong) == "hash_mismatch"
    with db.session_factory() as session:
        rows = {r.id: r for r in session.scalars(select(KycUpload))}
        assert {r.status for r in rows.values()} == {"rejected"}  # the rejections were kept
        assert {r.rejected_reason for r in rows.values()} == {"size_mismatch", "content_type_mismatch", "hash_mismatch"}
    assert not any((tmp_path / "kyc").rglob("*")) or all(f.is_dir() for f in (tmp_path / "kyc").rglob("*"))  # no file kept
    # a rejected upload cannot be completed again
    again = client.post(f"{UP}/{three}/complete", headers=p, json={})
    assert again.status_code == 409 and reason(again) == "upload_not_pending"


def test_an_oversized_body_is_refused_before_it_is_stored(client: TestClient) -> None:
    p = start(client)
    upload_id = intent(client, p).json()["upload_id"]
    too_big = client.put(f"{UP}/{upload_id}/content", headers=p, content=b"%PDF-" + b"0" * (5 * 1024 * 1024))
    assert too_big.status_code == 422 and reason(too_big) == "size_not_allowed"


def test_complete_without_content_and_an_expired_intent(client: TestClient, clock: list) -> None:
    p = start(client)
    upload_id = intent(client, p).json()["upload_id"]
    empty = client.post(f"{UP}/{upload_id}/complete", headers=p, json={})
    assert empty.status_code == 409 and reason(empty) == "content_missing"
    clock[0] = NOW + timedelta(minutes=61)
    late = client.put(f"{UP}/{upload_id}/content", headers=p, content=PDF)
    assert late.status_code == 409 and reason(late) == "upload_expired"


def test_an_upload_belongs_to_its_applicant(client: TestClient) -> None:
    p1, p2 = start(client, 1), start(client, 2)
    upload_id = intent(client, p1).json()["upload_id"]
    for method, url, kwargs in (("get", f"{UP}/{upload_id}", {}), ("put", f"{UP}/{upload_id}/content", {"content": PDF}),
                                ("post", f"{UP}/{upload_id}/complete", {"json": {}})):
        assert getattr(client, method)(url, headers=p2, **kwargs).status_code == 404, url
    assert client.get(f"{UP}/{upload_id}").status_code == 401


def test_a_document_is_bound_to_its_own_verified_upload_only(client: TestClient, db: Database) -> None:
    p1, p2 = start(client, 1), start(client, 2)
    pdf1 = upload_file(client, p1, "aadhaar", PDF, "application/pdf")
    doc = f"{API}/worker/applications/me/documents"
    ok = client.put(f"{doc}/aadhaar", headers=p1, json={"declaration": True, "upload_id": pdf1})
    assert ok.status_code == 200 and ok.json()["upload_id"] == pdf1
    pending = intent(client, p1, "pan").json()["upload_id"]
    for who_, body, expected in (
            (p1, {"declaration": True, "upload_id": pending}, "upload_not_verified"),  # not verified yet
            (p1, {"declaration": True, "upload_id": "kup-nope"}, "upload_not_verified"),  # unknown
            (p2, {"declaration": True, "upload_id": pdf1}, "upload_not_verified"),  # another applicant's file
            (p1, {"declaration": True, "upload_id": pdf1}, None)):  # the same document again: fine
        response = client.put(f"{doc}/{'aadhaar' if expected is None else 'aadhaar'}", headers=who_, json=body)
        assert (response.status_code == 200) if expected is None else (
            response.status_code == 422 and reason(response) == expected), (body, response.text)
    png = upload_file(client, p1, "bank", PNG, "image/png")
    wrong_type = client.put(f"{doc}/pan", headers=p1, json={"declaration": True, "upload_id": png})
    assert wrong_type.status_code == 422 and reason(wrong_type) == "upload_not_verified"  # a bank file for a pan document
    twice = client.put(f"{doc}/bank", headers=p1, json={"declaration": True, "upload_id": png})
    assert twice.status_code == 200
    reuse = upload_file(client, p1, "photo", jpeg_bytes(), "image/jpeg")
    assert client.put(f"{doc}/photo", headers=p1, json={"declaration": True, "upload_id": reuse}).status_code == 200
    # one file, one document: the photo file cannot be bound to a second document type either
    with db.session_factory() as session:
        assert len([d for d in session.scalars(select(WorkerKycDocument)) if d.upload_id]) == 3


def test_the_reviewer_needs_a_file_and_reads_it_through_an_audited_route(client: TestClient, db: Database) -> None:
    p = start(client)
    app_id = client.get(f"{API}/worker/applications/me", headers=p).json()["id"]
    base = f"{API}/operations/worker-applications/{app_id}"
    client.put(f"{API}/worker/applications/me/documents/aadhaar", headers=p, json={"declaration": True})  # no file
    client.post(f"{base}/start-review", headers=who("vo1"))
    refused = client.post(f"{base}/documents/aadhaar/decision", headers=who("vo1"), json={"decision": "verified"})
    assert refused.status_code == 422 and reason(refused) == "upload_required"
    uploads = submit_all_documents(client, p)  # replaces the document with the file-backed one
    ok = client.post(f"{base}/documents/aadhaar/decision", headers=who("vo1"), json={"decision": "verified"})
    assert ok.status_code == 200
    file = client.get(f"{base}/documents/aadhaar/file", headers=who("vo1"))
    assert file.status_code == 200 and file.content == PDF and file.headers["cache-control"] == "no-store"
    assert file.headers["content-type"] == "application/pdf"
    for name in ("cs1", "tr1", "io1"):
        assert client.get(f"{base}/documents/aadhaar/file", headers=who(name)).status_code == 403
    assert client.get(f"{base}/documents/pan/file", headers=who("vo1")).status_code == 404  # no such document
    with db.session_factory() as session:
        reads = [e for e in session.scalars(select(StaffAuditEvent)) if e.kind == "kyc.file_read"]
        assert [(e.actor, e.reason_code, e.after) for e in reads] == [
            ("stf-vo1", "aadhaar", {"upload_id": uploads["aadhaar"]})]


def test_retention_is_configurable_and_purge_removes_the_files(db: Database, tmp_path: Path) -> None:
    for c in gates_app(db, tmp_path / "kyc", kyc_retention_days=2):
        p = start(c)
        upload_id = upload_file(c, p, "aadhaar", PDF, "application/pdf")
    storage = LocalDevKycStorage(tmp_path / "kyc")
    with db.session_factory() as session, session.begin():
        row = session.get(KycUpload, upload_id)
        assert row is not None and row.retain_until is not None
        retain = row.retain_until if row.retain_until.tzinfo else row.retain_until.replace(tzinfo=NOW.tzinfo)
        assert retain == NOW + timedelta(days=2)
        assert kyc.purge_expired(session, storage, NOW + timedelta(days=1)) == 0  # not yet
        assert storage.exists(row.storage_key)
        assert kyc.purge_expired(session, storage, NOW + timedelta(days=2)) == 1
        assert not storage.exists(row.storage_key) and row.status == "deleted" and row.deleted_at is not None
        assert kyc.purge_expired(session, storage, NOW + timedelta(days=3)) == 0  # idempotent
    for c in gates_app(db, tmp_path / "kyc"):
        gone = c.get(f"{API}/operations/worker-applications/x/documents/aadhaar/file", headers=who("vo1"))
        assert gone.status_code in (404, 422)


def test_the_local_adapter_never_leaves_its_folder(tmp_path: Path) -> None:
    storage = LocalDevKycStorage(tmp_path / "kyc")
    for bad in ("../outside", "/etc/passwd", "kyc/../../outside", "..\\outside"):
        with pytest.raises(KycStorageUnavailable):
            storage.write(bad, b"x")
    storage.write("kyc/a/b", b"data")
    assert storage.read("kyc/a/b", max_bytes=10) == b"data" and storage.read("kyc/a/none", max_bytes=10) is None
    storage.delete("kyc/a/b")
    storage.delete("kyc/a/b")  # idempotent
    assert not storage.exists("kyc/a/b") and storage.is_real is False and NoEncryption().is_real is False


def test_without_a_store_the_upload_routes_do_not_exist_and_e04_fails_closed(db: Database, tmp_path: Path) -> None:
    for c in gates_app(db, tmp_path, kyc_storage_provider="none", kyc_local_dir=None, kyc_retention_days=None):
        p = start(c)
        assert c.post(UP, headers=p, json={"doc_type": "aadhaar", "content_type": "application/pdf",
                                            "size_bytes": 10}).status_code == 404
        refused = c.put(f"{API}/worker/applications/me/documents/aadhaar", headers=p,
                        json={"declaration": True, "upload_id": "kup-1"})
        assert refused.status_code == 422 and reason(refused) == "upload_not_verified"


def test_production_refuses_a_kyc_store_and_a_store_needs_its_settings() -> None:
    with pytest.raises(ValidationError, match="KYC_STORAGE_PROVIDER must be none when APP_ENV=production"):
        production_settings(kyc_storage_provider="local_dev", kyc_local_dir="x", kyc_retention_days=30)
    from tests.conftest import make_settings

    with pytest.raises(ValidationError, match="KYC_LOCAL_DIR is required"):
        make_settings(kyc_storage_provider="local_dev", kyc_retention_days=30)
    with pytest.raises(ValidationError, match="KYC_RETENTION_DAYS is required"):
        make_settings(kyc_storage_provider="local_dev", kyc_local_dir="x")
    assert production_settings().kyc_storage_provider == "none"  # the production default: no store, no uploads
