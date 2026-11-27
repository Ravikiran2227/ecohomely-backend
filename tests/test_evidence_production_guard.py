"""Phase 2.5B: the production startup guard (Option A), `mock://` in every
configuration, and the daily integrity check (design, read-only).

- Production refuses a non-real evidence storage, and refuses
  EVIDENCE_STORAGE_REQUIRED without a real provider. Phase 2.9A: production
  also refuses to START unless enforcement is complete — a real provider,
  a verifier of real evidence and EVIDENCE_STORAGE_REQUIRED on — in
  `Settings` and again in `create_app` (closing Phase 2.8E R1).
- `mock://` never passes the evidence gate: not with a verifier that accepts
  everything, not with storage flagged as real, not with the requirement on.
- `PersistedEvidenceVerifier` never trusts the database status alone, and an
  unreachable storage fails closed (503).
- `integrity_check` re-reads verified objects, reports mismatches and outages,
  and changes nothing.

File-backed SQLite and the in-memory TEST storage double only; no shared
database, no cloud resources."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

import app.db.models  # noqa: F401
from app.core.errors import ApiError, ErrorCode
from app.db.base import Base
from app.db.session import Database
from app.evidence.models import EvidenceUpload, UploadStatus
from app.evidence.processing import process_image
from app.evidence.storage import evidence_key, incoming_key
from app.evidence.verifier import PersistedEvidenceVerifier, integrity_check, upload_reference
from app.jobs.completion_models import JobEvidence
from app.jobs.models import Job
from app.main import create_app
from app.reclean.evidence import NoEvidenceStore, is_placeholder, require_verifiable_evidence
from app.workers.models import Worker
from app.core.config import Settings
from tests.conftest import FakeCustomerIdentityProvider, make_settings, production_settings
from tests.evidence_fakes import InMemoryEvidenceStorage, jpeg_bytes
from tests.production_auth import FakeWorkerIdentityProvider, seed_staff, verifier

T0 = datetime(2030, 1, 3, 5, 0, tzinfo=UTC)


class AcceptEverythingVerifier:
    """TEST ONLY: the most permissive verifier imaginable."""

    verifies_real_evidence = True

    def is_verifiable(self, evidence: Any) -> bool:
        return True


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'guard.db'}")
    Base.metadata.create_all(db.engine)
    seed_staff(db)
    yield db
    db.dispose()


def _production(database: Database, **kwargs: Any) -> Any:
    """Production settings (`PRODUCTION_SETTINGS`, Azure Blob configured: the
    real adapter is built unless a storage is injected; no network call)."""
    settings = kwargs.pop("settings", None)
    if not isinstance(settings, Settings):
        settings = production_settings(**(settings or {}))
    return create_app(settings, database=database,
                      customer_identity_provider=FakeCustomerIdentityProvider({}),
                      worker_identity_provider=FakeWorkerIdentityProvider({}), staff_verifier=verifier(), **kwargs)


def _unchecked(**overrides: Any) -> Settings:
    """TEST ONLY: production settings that skip validation, standing in for a
    configuration that slipped past `Settings` — `create_app` must still refuse."""
    return production_settings().model_copy(update=overrides)


# --- Defaults and the startup guard ----------------------------------------------------------------------------


def test_every_evidence_switch_is_off_by_default() -> None:
    settings = make_settings()
    assert settings.re_clean_workflow_enabled is False
    assert settings.evidence_storage_required is False
    assert settings.evidence_storage_provider == "none"


def test_there_is_no_fake_storage_provider_setting() -> None:
    for provider in ("memory", "fake", "mock", "local"):
        with pytest.raises(ValidationError):
            make_settings(evidence_storage_provider=provider)


def test_production_cannot_require_evidence_without_a_real_provider() -> None:
    with pytest.raises(ValidationError, match="EVIDENCE_STORAGE_REQUIRED needs a real EVIDENCE_STORAGE_PROVIDER"):
        production_settings(evidence_storage_provider="none")


def test_production_refuses_a_test_storage_double(database: Database) -> None:
    with pytest.raises(RuntimeError, match="Only a real evidence storage provider"):
        _production(database, evidence_storage=InMemoryEvidenceStorage(is_real=False))


def test_requiring_evidence_without_any_storage_is_refused_in_every_environment(database: Database) -> None:
    with pytest.raises(RuntimeError, match="EVIDENCE_STORAGE_REQUIRED needs a configured evidence storage"):
        create_app(make_settings(evidence_storage_required=True), database=database)


@pytest.mark.parametrize(("overrides", "message"), [
    ({"evidence_storage_required": False},
     "EVIDENCE_STORAGE_REQUIRED must be true when APP_ENV=production"),
    ({"evidence_storage_provider": "none", "evidence_storage_required": False},
     "EVIDENCE_STORAGE_PROVIDER must be a real provider"),
])
def test_production_settings_refuse_anything_but_enforced_real_evidence(overrides: dict[str, Any],
                                                                        message: str) -> None:
    """Phase 2.9A (R1): the configuration that silently allowed `mock://`
    evidence and first-visit passes without photos no longer loads."""
    with pytest.raises(ValidationError, match=message):
        production_settings(**overrides)


@pytest.mark.parametrize(("overrides", "storage", "verifier_", "unmet"), [
    ({"evidence_storage_required": False}, InMemoryEvidenceStorage(is_real=True), None,
     ["EVIDENCE_STORAGE_REQUIRED is off"]),
    ({"evidence_storage_provider": "none", "evidence_storage_required": False}, None, None,
     ["no real evidence storage provider", "cannot verify real evidence", "EVIDENCE_STORAGE_REQUIRED is off"]),
    ({}, InMemoryEvidenceStorage(is_real=True), NoEvidenceStore(), ["cannot verify real evidence"]),
])
def test_production_refuses_to_start_without_enforced_real_evidence(
        database: Database, overrides: dict[str, Any], storage: Any, verifier_: Any, unmet: list[str]) -> None:
    """Phase 2.9A (R1): the Phase 2.5B readiness report is now a startup
    refusal, also when a configuration slipped past `Settings`."""
    with pytest.raises(RuntimeError, match="refusing to start") as refused:
        _production(database, settings=_unchecked(**overrides), evidence_storage=storage,
                    evidence_verifier=verifier_)
    assert all(item in str(refused.value) for item in unmet), str(refused.value)


def test_production_with_storage_flagged_real_uses_the_persisted_verifier(
        database: Database, caplog: pytest.LogCaptureFixture) -> None:
    """Stands in for the Phase 2.5C adapter: the verifier re-reads storage,
    and the complete configuration starts without any warning."""
    with caplog.at_level(logging.WARNING, logger="app.main"):
        app = _production(database, evidence_storage=InMemoryEvidenceStorage(is_real=True))
    assert isinstance(app.state.evidence_verifier, PersistedEvidenceVerifier)
    assert app.state.evidence_verifier.verifies_real_evidence is True
    assert app.state.settings.evidence_storage_required is True
    assert not [r for r in caplog.records if "evidence" in r.getMessage().lower()]


def test_production_still_refuses_the_re_clean_workflow_without_real_evidence(database: Database) -> None:
    with pytest.raises(RuntimeError, match="RE_CLEAN_WORKFLOW_ENABLED needs an evidence verifier"):
        _production(database, settings={"re_clean_workflow_enabled": True},
                    evidence_storage=InMemoryEvidenceStorage(is_real=True), evidence_verifier=NoEvidenceStore())


# --- mock:// in every configuration ----------------------------------------------------------------------------

PLACEHOLDERS = ["mock://before-1", "MOCK://after", "  mock://x", "Mock://y"]


def _evidence(reference: str, **kwargs: Any) -> JobEvidence:
    return JobEvidence(id="evd-1", job_id="job-1", worker_id="w-1", evidence_type="after", reference=reference,
                       captured_at=T0, **kwargs)


@pytest.mark.parametrize("reference", PLACEHOLDERS)
def test_placeholders_are_recognised(reference: str) -> None:
    assert is_placeholder(reference)


@pytest.mark.parametrize("reference", PLACEHOLDERS)
@pytest.mark.parametrize("make_verifier", [
    NoEvidenceStore,
    AcceptEverythingVerifier,
    lambda: PersistedEvidenceVerifier(InMemoryEvidenceStorage(is_real=True)),
    lambda: PersistedEvidenceVerifier(InMemoryEvidenceStorage(is_real=False)),
])
def test_mock_references_never_pass_whatever_the_verifier(reference: str, make_verifier: Any) -> None:
    with pytest.raises(ApiError) as refused:
        require_verifiable_evidence([_evidence(reference)], make_verifier())
    assert refused.value.code == ErrorCode.CONFLICT
    assert refused.value.details["reason"] == "evidence_not_verifiable"


def test_a_mock_item_spoils_an_otherwise_accepted_set() -> None:
    good = _evidence("evidence:eup-1")
    good.id = "evd-good"
    with pytest.raises(ApiError) as refused:
        require_verifiable_evidence([good, _evidence("mock://after")], AcceptEverythingVerifier())
    assert refused.value.details["unverifiable_evidence_ids"] == ["evd-1"]


def test_no_evidence_never_passes() -> None:
    with pytest.raises(ApiError):
        require_verifiable_evidence([], AcceptEverythingVerifier())


# --- Persisted verification and the integrity check ------------------------------------------------------------


def _seed_verified(db: Database, storage: InMemoryEvidenceStorage, job_id: str, upload_id: str,
                   color: tuple[int, int, int]) -> str:
    """A verified upload whose processed JPEG is in storage, plus the
    evidence item that links it. Returns the evidence id."""
    processed = process_image(jpeg_bytes(color=color), declared_content_type="image/jpeg", max_bytes=10_000_000)
    assert not hasattr(processed, "reason")
    key = evidence_key(job_id, upload_id)
    storage.objects[key] = (processed.jpeg, "image/jpeg")  # type: ignore[union-attr]
    with db.session_factory() as session, session.begin():
        session.add(EvidenceUpload(
            id=upload_id, job_id=job_id, worker_id="w-1", evidence_type="after", client_upload_id=f"c-{upload_id}",
            status=UploadStatus.VERIFIED.value, declared_content_type="image/jpeg", declared_size_bytes=1000,
            incoming_key=incoming_key(job_id, upload_id), storage_key=key, content_type="image/jpeg",
            size_bytes=processed.size_bytes, width_px=processed.width_px,  # type: ignore[union-attr]
            height_px=processed.height_px, sha256=processed.sha256,  # type: ignore[union-attr]
            source_sha256=processed.source_sha256, source_format="JPEG",  # type: ignore[union-attr]
            expires_at=T0, verified_at=T0, created_at=T0, updated_at=T0))
        session.flush()
        session.add(JobEvidence(id=f"evd-{upload_id}", job_id=job_id, worker_id="w-1", evidence_type="after",
                                reference=upload_reference(upload_id), evidence_upload_id=upload_id,
                                captured_at=T0))
    return f"evd-{upload_id}"


@pytest.fixture
def seeded(database: Database) -> Database:
    with database.session_factory() as session, session.begin():
        session.add(Worker(id="w-1", workforce_type="employee", name="Ravi", phone="+919000000001",
                           service_category="Cleaning", active=True))
        session.flush()
        session.add(Job(id="job-1", customer_name="C", service_category="Cleaning",
                        package_name="Deep Home Cleaning", address="1 Test Street", area="Indiranagar",
                        latitude=12.97, longitude=77.59, scheduled_at=T0, estimated_duration_minutes=60,
                        priority="normal", status="quality_review", assigned_worker_id="w-1"))
    return database


def _verify(db: Database, storage: InMemoryEvidenceStorage, evidence_id: str) -> bool:
    with db.session_factory() as session:
        return PersistedEvidenceVerifier(storage).is_verifiable(session.get(JobEvidence, evidence_id))


def test_a_verified_status_alone_never_passes(seeded: Database) -> None:
    storage = InMemoryEvidenceStorage(is_real=True)
    evidence_id = _seed_verified(seeded, storage, "job-1", "eup-1", (10, 20, 30))
    assert _verify(seeded, storage, evidence_id)

    storage.tamper(evidence_key("job-1", "eup-1"), jpeg_bytes(color=(99, 99, 99)))
    assert not _verify(seeded, storage, evidence_id)

    storage.delete(evidence_key("job-1", "eup-1"))
    assert not _verify(seeded, storage, evidence_id)


def test_unreachable_storage_fails_closed_with_503(seeded: Database) -> None:
    storage = InMemoryEvidenceStorage(is_real=True)
    evidence_id = _seed_verified(seeded, storage, "job-1", "eup-1", (10, 20, 30))
    storage.available = False
    with seeded.session_factory() as session:
        with pytest.raises(ApiError) as refused:
            require_verifiable_evidence([session.get(JobEvidence, evidence_id)],
                                        PersistedEvidenceVerifier(storage))
    assert refused.value.code == ErrorCode.UNAVAILABLE
    assert refused.value.details["reason"] == "evidence_storage_unavailable"


def test_the_integrity_check_reports_mismatches_and_changes_nothing(seeded: Database) -> None:
    storage = InMemoryEvidenceStorage(is_real=True)
    for n, color in enumerate([(10, 20, 30), (40, 50, 60), (70, 80, 90)], start=1):
        _seed_verified(seeded, storage, "job-1", f"eup-{n}", color)
    storage.tamper(evidence_key("job-1", "eup-2"), b"not the stored photo")
    storage.delete(evidence_key("job-1", "eup-3"))
    objects_before = dict(storage.objects)
    calls_before = len(storage.calls)

    with seeded.session_factory() as session:
        report = integrity_check(session, storage)
        statuses = set(session.scalars(select(EvidenceUpload.status)).all())
    assert (report.checked, report.mismatched_upload_ids, report.storage_unavailable) == (
        3, ["eup-2", "eup-3"], False)
    assert statuses == {UploadStatus.VERIFIED.value}
    assert storage.objects == objects_before
    assert {op for op, _ in storage.calls[calls_before:]} == {"read"}

    with seeded.session_factory() as session:
        resumed = integrity_check(session, storage, after_id="eup-1", limit=1)
    assert (resumed.checked, resumed.mismatched_upload_ids, resumed.last_checked_id) == (1, ["eup-2"], "eup-2")
    assert report.last_checked_id == "eup-3"


def test_the_integrity_check_stops_and_reports_a_storage_outage(seeded: Database) -> None:
    storage = InMemoryEvidenceStorage(is_real=True)
    _seed_verified(seeded, storage, "job-1", "eup-1", (10, 20, 30))
    storage.available = False
    with seeded.session_factory() as session:
        report = integrity_check(session, storage)
    assert (report.checked, report.mismatched_upload_ids, report.storage_unavailable) == (0, [], True)
    assert report.last_checked_id is None  # resume from where it started


# --- Phase 2.9C: the request-time requirement -------------------------------------------------------------------


@pytest.mark.parametrize(("settings", "required"), [
    (lambda: _unchecked(evidence_storage_required=False), True),  # production: forced, whatever the flag says
    (lambda: production_settings(), True),
    (lambda: make_settings(), False),                             # development/test: the flag decides
    (lambda: make_settings(evidence_storage_required=True), True),
    (lambda: None, False),                                        # no settings attached
])
def test_every_production_request_requires_stored_evidence(settings: Any, required: bool) -> None:
    """Defence in depth behind the startup refusal: the submission and
    quality-pass routes take `evidence_required_for_all_jobs`, which is true
    for any production app even if the setting were off."""
    from types import SimpleNamespace

    from app.reclean.dependencies import evidence_required_for_all_jobs

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings())))
    assert evidence_required_for_all_jobs(request) is required  # type: ignore[arg-type]
