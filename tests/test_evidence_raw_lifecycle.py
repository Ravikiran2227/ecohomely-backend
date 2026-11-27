"""Phase 2.5C: the raw upload lifecycle — the raw object is deleted only
after the processed photo is durably stored AND the upload's `verified`
state is committed; failures keep the only valid copy; retries are bounded;
rejected/expired raw objects are quarantined and cleaned up; duplicate and
concurrent completions finalise once.

SQLite and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`); the
concurrency test needs PostgreSQL row locks."""

import threading
import time
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.auth.identity import AuthenticatedWorker
from app.db.session import Database
from app.evidence import service
from app.evidence.lifecycle import cleanup_raw_uploads
from app.evidence.models import EvidenceAccessLog, EvidenceUpload
from app.evidence.service import EvidenceLimits
from app.evidence.storage import EvidenceStorageUnavailable
from tests.evidence_fakes import InMemoryEvidenceStorage, jpeg_bytes, png_bytes
from tests.test_evidence_lifecycle import (  # noqa: F401 - `database` and `env` are fixtures
    WORKER_ID, Env, _env, add_job, audit, complete_checklist, database, env, intent,
)

LIMITS = EvidenceLimits()


def _start(env: Env, job_id: str = "job-1", cid: str = "cid-raw-1", data: bytes | None = None,
           content_type: str = "image/jpeg") -> tuple[str, str]:
    """An uploaded but not yet completed photo: (upload id, completion path)."""
    data = data if data is not None else jpeg_bytes()
    created = intent(env, job_id, "before", cid, data=data, content_type=content_type)
    assert created.status_code == 201, created.text
    env.storage.client_put(created.json()["upload_request"], data, now=env.clock.now)
    upload_id = created.json()["upload"]["id"]
    return upload_id, f"/worker/jobs/{job_id}/evidence/uploads/{upload_id}/complete"


def _row(db: Database, upload_id: str) -> EvidenceUpload:
    with db.session_factory() as session:
        row = session.get(EvidenceUpload, upload_id)
        assert row is not None
        return row


def _raw(upload_id: str, job_id: str = "job-1") -> str:
    return f"incoming/{job_id}/{upload_id}"


def _processed(upload_id: str, job_id: str = "job-1") -> str:
    return f"evidence/{job_id}/{upload_id}.jpg"


def _unavailable_delete(key: str) -> None:
    raise EvidenceStorageUnavailable("delete")


class CommitCheckingStorage(InMemoryEvidenceStorage):
    """Records, at each raw deletion, the upload status another connection sees."""

    def __init__(self, database: Database) -> None:
        super().__init__()
        self.database = database
        self.status_seen_at_delete: list[str] = []

    def delete(self, key: str) -> None:
        if key.startswith("incoming/"):
            with self.database.session_factory() as other:
                self.status_seen_at_delete.append(other.get(EvidenceUpload, key.rsplit("/", 1)[1]).status)
        super().delete(key)


# --- Delete only after durable finalisation ---------------------------------------------------------------------


def test_the_raw_object_is_deleted_only_after_verified_is_committed(database: Database) -> None:
    storage = CommitCheckingStorage(database)
    for env in _env(database, storage=storage):
        add_job(database, "job-1")
        upload_id, path = _start(env)
        assert env.post(path).json()["upload"]["status"] == "verified"
        assert storage.status_seen_at_delete == ["verified"]  # committed before the delete
        assert set(storage.objects) == {_processed(upload_id)}
        assert _row(database, upload_id).incoming_deleted_at is not None


@pytest.mark.parametrize("breakage, reason", [
    ("available", "evidence_storage_unavailable"),        # storage unreachable
    ("fail_writes", "evidence_storage_unavailable"),      # the processed write fails
    ("drop_writes", "evidence_integrity_unconfirmed"),    # the write "succeeds" but nothing is stored
    ("tamper_writes", "evidence_integrity_unconfirmed"),  # different bytes are stored
])
def test_a_partial_failure_keeps_the_raw_object_and_a_retry_succeeds(env: Env, breakage: str, reason: str) -> None:
    add_job(env.database, "job-1")
    upload_id, path = _start(env)
    original_write = env.storage.write
    if breakage == "tamper_writes":
        env.storage.write = lambda key, data, content_type: original_write(key, data[:-10] + b"x" * 10,  # type: ignore[method-assign]
                                                                           content_type=content_type)
    else:
        setattr(env.storage, breakage, breakage != "available")

    failed = env.post(path)
    assert failed.status_code == 503 and failed.json()["error"]["details"] == {"reason": reason}
    row = _row(env.database, upload_id)
    assert (row.status, row.completion_attempts, row.incoming_deleted_at) == ("pending", 1, None)
    assert row.storage_key is None and row.sha256 is None
    assert _raw(upload_id) in env.storage.objects  # the only valid copy is kept
    assert audit(env.database, "job-1")[-1] == ("completion_failed", "worker", WORKER_ID)

    env.storage.write = original_write  # type: ignore[method-assign]
    env.storage.available, env.storage.fail_writes, env.storage.drop_writes = True, False, False
    retried = env.post(path)
    assert retried.json()["upload"]["status"] == "verified"
    assert set(env.storage.objects) == {_processed(upload_id)}
    assert _row(env.database, upload_id).last_failure_reason is None


def test_an_unexpected_processing_crash_keeps_the_raw_object(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    add_job(env.database, "job-1")
    upload_id, path = _start(env)

    def crash(*_: Any, **__: Any) -> Any:
        raise RuntimeError("decoder bug")

    monkeypatch.setattr(service, "process_image", crash)
    failed = env.post(path)
    assert failed.status_code == 503
    assert failed.json()["error"]["details"] == {"reason": "evidence_processing_failed"}
    assert _row(env.database, upload_id).status == "pending" and _raw(upload_id) in env.storage.objects
    monkeypatch.undo()
    assert env.post(path).json()["upload"]["status"] == "verified"


def test_a_failed_raw_deletion_is_retried_by_a_repeated_completion(env: Env) -> None:
    add_job(env.database, "job-1")
    upload_id, path = _start(env)
    env.storage.delete = _unavailable_delete  # type: ignore[method-assign]
    first = env.post(path)
    assert first.status_code == 200 and first.json()["upload"]["status"] == "verified"  # finalised regardless
    assert _raw(upload_id) in env.storage.objects and _row(env.database, upload_id).incoming_deleted_at is None

    del env.storage.delete  # back to the class method
    second = env.post(path)
    assert second.json()["upload"] == first.json()["upload"]
    assert _raw(upload_id) not in env.storage.objects
    assert [a for a, _, _ in audit(env.database, "job-1")].count("upload_verified") == 1


def test_duplicate_completions_finalise_once(env: Env) -> None:
    add_job(env.database, "job-1")
    upload_id, path = _start(env)
    responses = [env.post(path).json()["upload"] for _ in range(3)]
    assert all(r == responses[0] for r in responses) and responses[0]["status"] == "verified"
    actions = [a for a, _, _ in audit(env.database, "job-1")]
    assert (actions.count("upload_verified"), actions.count("incoming_deleted")) == (1, 1)
    writes = [k for op, k in env.storage.calls if op == "write"]
    assert writes == [_processed(upload_id)]


def test_the_retry_limit_is_bounded_and_the_upload_then_expires(database: Database) -> None:
    for env in _env(database, evidence_max_completion_attempts=2):
        add_job(database, "job-1")
        upload_id, path = _start(env)
        env.storage.fail_writes = True
        assert [env.post(path).status_code for _ in range(2)] == [503, 503]
        env.storage.fail_writes = False
        limited = env.post(path)
        assert limited.status_code == 409
        assert limited.json()["error"]["details"]["reason"] == "upload_retry_limit_reached"
        assert _row(database, upload_id).status == "pending" and _raw(upload_id) in env.storage.objects

        limits = EvidenceLimits(max_completion_attempts=2)
        with database.session_factory() as session:
            report = cleanup_raw_uploads(session, env.storage, now=env.clock.now + timedelta(hours=2), limits=limits)
        assert report.expired == [upload_id] and report.deleted == []  # expired, raw quarantined
        with database.session_factory() as session:
            report = cleanup_raw_uploads(session, env.storage, now=env.clock.now + timedelta(hours=75),
                                         limits=limits)
        assert report.deleted == [upload_id] and _raw(upload_id) not in env.storage.objects


def test_raw_objects_are_never_evidence(env: Env) -> None:
    """A pending or rejected upload cannot be submitted or read; only the
    processed object of a verified upload ever is."""
    add_job(env.database, "job-1")
    pending_id, _ = _start(env, cid="cid-raw-pending")
    rejected_id, rejected_path = _start(env, cid="cid-raw-bad", data=jpeg_bytes((100, 100)))
    assert env.post(rejected_path).json()["upload"]["status"] == "rejected"
    complete_checklist(env, "job-1")
    for upload_id in (pending_id, rejected_id):
        response = env.post("/worker/jobs/job-1/evidence",
                            json={"items": [{"type": "before", "upload_id": upload_id},
                                            {"type": "after", "reference": "x"}]})
        assert response.status_code == 422
        assert response.json()["error"]["details"]["reason"] == "invalid_evidence_upload"
    assert not any(op == "signed_read" for op, _ in env.storage.calls)


# --- Concurrency (PostgreSQL row locks) -------------------------------------------------------------------------


class SlowFirstReadStorage(InMemoryEvidenceStorage):
    def __init__(self) -> None:
        super().__init__()
        self._first = True
        self._lock = threading.Lock()

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        with self._lock:
            slow, self._first = self._first and key.startswith("incoming/"), False
        if slow:
            time.sleep(0.5)  # the second completion arrives while the first holds the row lock
        return super().read(key, max_bytes=max_bytes)


def test_concurrent_completions_verify_once_and_delete_the_raw_once(database: Database) -> None:
    if database.engine.dialect.name != "postgresql":
        pytest.skip("row locks: PostgreSQL only")
    storage = SlowFirstReadStorage()
    for env in _env(database, storage=storage):
        add_job(database, "job-1")
        upload_id, _ = _start(env)
        worker = AuthenticatedWorker(worker_id=WORKER_ID, workforce_type="employee")
        results: list[Any] = []

        def complete() -> None:
            with database.session_factory() as session:
                try:
                    results.append(service.complete_upload(session, storage, LIMITS, "job-1", upload_id, worker,
                                                           env.clock.now).status)
                    session.commit()
                except Exception as exc:  # noqa: BLE001
                    results.append(exc)

        threads = [threading.Thread(target=complete) for _ in range(2)]
        for thread in threads:
            thread.start()
            time.sleep(0.1)
        for thread in threads:
            thread.join(timeout=30)
        assert results == ["verified", "verified"]
        with database.session_factory() as session:
            actions = list(session.scalars(select(EvidenceAccessLog.action)
                                           .where(EvidenceAccessLog.upload_id == upload_id)))
        assert (actions.count("upload_verified"), actions.count("incoming_deleted")) == (1, 1)
        assert [k for op, k in storage.calls if op == "write"] == [_processed(upload_id)]
        assert set(storage.objects) == {_processed(upload_id)}


# --- Raw cleanup ------------------------------------------------------------------------------------------------


def _cleanup(env: Env, *, after: timedelta, **kwargs: Any) -> Any:
    with env.database.session_factory() as session:
        return cleanup_raw_uploads(session, env.storage, now=env.clock.now + after, limits=LIMITS, **kwargs)


def test_cleanup_quarantines_rejected_raw_objects_then_deletes_them(env: Env) -> None:
    add_job(env.database, "job-1")
    upload_id, path = _start(env, data=png_bytes(), content_type="image/jpeg")  # content type mismatch
    assert env.post(path).json()["upload"]["status"] == "rejected"
    assert _cleanup(env, after=timedelta(hours=71)).deleted == []
    assert _raw(upload_id) in env.storage.objects
    report = _cleanup(env, after=timedelta(hours=73))
    assert report.deleted == [upload_id] and env.storage.objects == {}
    assert audit(env.database, "job-1")[-1] == ("incoming_deleted", "system", None)
    assert _cleanup(env, after=timedelta(hours=80)).deleted == []  # done once


def test_cleanup_leaves_pending_uploads_and_never_touches_evidence(env: Env) -> None:
    add_job(env.database, "job-1")
    pending_id, _ = _start(env, cid="cid-raw-pending")
    verified_id, path = _start(env, cid="cid-raw-ok", data=jpeg_bytes(color=(9, 9, 9)))
    assert env.post(path).json()["upload"]["status"] == "verified"
    before = len(env.storage.calls)
    report = _cleanup(env, after=timedelta(minutes=30))
    assert report.expired == [] and report.deleted == []
    assert _raw(pending_id) in env.storage.objects and _processed(verified_id) in env.storage.objects
    assert not [k for op, k in env.storage.calls[before:] if op == "delete" and not k.startswith("incoming/")]


def test_cleanup_finishes_a_verified_uploads_failed_raw_deletion(env: Env) -> None:
    add_job(env.database, "job-1")
    upload_id, path = _start(env)
    env.storage.delete = _unavailable_delete  # type: ignore[method-assign]
    assert env.post(path).json()["upload"]["status"] == "verified"
    del env.storage.delete  # back to the class method
    report = _cleanup(env, after=timedelta(seconds=1))
    assert report.deleted == [upload_id] and set(env.storage.objects) == {_processed(upload_id)}


def test_a_raw_object_rewritten_before_its_link_expired_is_deleted_again(env: Env) -> None:
    add_job(env.database, "job-1")
    data = jpeg_bytes()
    created = intent(env, "job-1", "before", "cid-raw-again", data=data).json()
    env.storage.client_put(created["upload_request"], data, now=env.clock.now)
    upload_id = created["upload"]["id"]
    assert env.post(f"/worker/jobs/job-1/evidence/uploads/{upload_id}/complete").json()["upload"]["status"] == "verified"
    env.storage.client_put(created["upload_request"], data, now=env.clock.now)  # the link is still valid
    assert _cleanup(env, after=timedelta(minutes=5)).deleted == []      # link still valid: wait
    report = _cleanup(env, after=timedelta(minutes=11))                  # link expired: delete again
    assert report.deleted == [upload_id] and set(env.storage.objects) == {_processed(upload_id)}
    assert _cleanup(env, after=timedelta(minutes=20)).deleted == []


def test_cleanup_is_bounded_and_stops_at_a_storage_outage(env: Env) -> None:
    add_job(env.database, "job-1")
    ids = []
    for n in range(3):
        upload_id, path = _start(env, cid=f"cid-raw-bad-{n}", data=jpeg_bytes((100 + n, 100)))
        assert env.post(path).json()["upload"]["status"] == "rejected"
        ids.append(upload_id)
    assert len(_cleanup(env, after=timedelta(hours=73), batch=1).deleted) == 1
    env.storage.available = False
    report = _cleanup(env, after=timedelta(hours=73))
    assert report.storage_unavailable and report.deleted == []
    env.storage.available = True
    assert len(_cleanup(env, after=timedelta(hours=73)).deleted) == 2
    assert env.storage.objects == {}


# --- Decision 1: cleanup failure, verified-evidence protection, Azure backstop alignment ----------------------


def test_cleanup_never_deletes_verified_evidence_whatever_the_state_or_time(env: Env) -> None:
    add_job(env.database, "job-1")
    verified_id, path = _start(env, cid="cid-keep-ok", data=jpeg_bytes(color=(3, 3, 3)))
    assert env.post(path).json()["upload"]["status"] == "verified"
    rejected_id, bad_path = _start(env, cid="cid-keep-bad", data=jpeg_bytes((100, 100)))
    assert env.post(bad_path).json()["upload"]["status"] == "rejected"
    pending_id, _ = _start(env, cid="cid-keep-pending", data=jpeg_bytes(color=(4, 4, 4)))
    for years in (1, 10):
        _cleanup(env, after=timedelta(days=365 * years))
    assert set(env.storage.objects) == {_processed(verified_id)}  # every raw object gone, the evidence kept
    assert all(k.startswith("incoming/") for op, k in env.storage.calls if op == "delete")
    assert {_row(env.database, i).status for i in (verified_id, rejected_id, pending_id)} == {
        "verified", "rejected", "expired"}


def test_cleanup_refuses_a_row_whose_raw_key_is_not_its_own(env: Env) -> None:
    add_job(env.database, "job-1")
    verified_id, path = _start(env, cid="cid-own-ok", data=jpeg_bytes(color=(5, 5, 5)))
    assert env.post(path).json()["upload"]["status"] == "verified"
    rejected_id, bad_path = _start(env, cid="cid-own-bad", data=jpeg_bytes((100, 100)))
    assert env.post(bad_path).json()["upload"]["status"] == "rejected"
    with env.database.session_factory() as session, session.begin():  # a corrupted row pointing at evidence
        session.get(EvidenceUpload, rejected_id).incoming_key = _processed(verified_id)  # type: ignore[union-attr]
    report = _cleanup(env, after=timedelta(hours=73))
    assert report.refused == [rejected_id] and report.deleted == []
    assert _processed(verified_id) in env.storage.objects and _raw(rejected_id) in env.storage.objects


def test_a_cleanup_failure_mid_batch_leaves_consistent_state(env: Env) -> None:
    add_job(env.database, "job-1")
    ids = []
    for n in range(3):
        upload_id, path = _start(env, cid=f"cid-mid-{n}", data=jpeg_bytes((100 + n, 100)))
        assert env.post(path).json()["upload"]["status"] == "rejected"
        ids.append(upload_id)
    ids.sort()
    original = InMemoryEvidenceStorage.delete

    def failing_second(self: InMemoryEvidenceStorage, key: str) -> None:
        if key == _raw(ids[1]):
            raise EvidenceStorageUnavailable("delete")
        original(self, key)

    env.storage.delete = failing_second.__get__(env.storage)  # type: ignore[method-assign]
    report = _cleanup(env, after=timedelta(hours=73))
    assert report.deleted == [ids[0]] and report.storage_unavailable
    assert [_row(env.database, i).incoming_deleted_at is not None for i in ids] == [True, False, False]
    assert {_raw(ids[1]), _raw(ids[2])} <= set(env.storage.objects)
    del env.storage.delete
    assert _cleanup(env, after=timedelta(hours=74)).deleted == ids[1:]
    assert env.storage.objects == {}


def test_the_azure_backstop_rule_targets_only_raw_blobs_and_outlasts_the_application() -> None:
    from app.evidence.lifecycle import (
        azure_lifecycle_policy, backstop_days, check_azure_lifecycle_policy, raw_retention_upper_bound,
    )

    for limits in (EvidenceLimits(), EvidenceLimits(quarantine=timedelta(hours=720), pending_ttl=timedelta(days=1))):
        policy = azure_lifecycle_policy("evidence", limits)
        check_azure_lifecycle_policy(policy, "evidence", limits)
        rule = policy["rules"][0]["definition"]
        assert rule["filters"]["prefixMatch"] == ["evidence/incoming/"]
        days = rule["actions"]["baseBlob"]["delete"]["daysAfterCreationGreaterThan"]
        assert days == backstop_days(limits) and timedelta(days=days) > raw_retention_upper_bound(limits)
    assert backstop_days(EvidenceLimits()) == 7

    def rule(prefix: list[str], days: int = 30, actions: dict | None = None) -> dict:
        return {"rules": [{"name": "r", "definition": {
            "filters": {"prefixMatch": prefix},
            "actions": actions or {"baseBlob": {"delete": {"daysAfterCreationGreaterThan": days}}}}}]}

    for bad in (rule(["evidence/"]), rule(["evidence/evidence/"]), rule([]), rule(["evidence/incoming/", "evidence/"]),
                rule(["evidence/incoming/"], days=3),
                rule(["evidence/incoming/"], actions={"snapshot": {"delete": {"daysAfterCreationGreaterThan": 30}}}),
                rule(["evidence/incoming/"], actions={"baseBlob": {"delete": {"daysAfterLastAccessTimeGreaterThan": 30}}})):
        with pytest.raises(ValueError):
            check_azure_lifecycle_policy(bad, "evidence", EvidenceLimits())


# --- M10/R1: decode capacity and the confirmed attack samples through the real route ------


def test_a_busy_decoder_answers_503_without_reading_the_photo_or_counting_an_attempt(
        env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.evidence import processing

    add_job(env.database, "job-1")
    upload_id, path = _start(env)
    reads: list[str] = []
    original_read = env.storage.read

    def counting_read(key: str, *, max_bytes: int) -> bytes | None:
        reads.append(key)
        return original_read(key, max_bytes=max_bytes)

    monkeypatch.setattr(env.storage, "read", counting_read)
    slot = threading.BoundedSemaphore(1)
    monkeypatch.setattr(processing, "_decode_slots", slot)
    monkeypatch.setattr(processing, "DECODE_SLOT_TIMEOUT_SECONDS", 0.05)
    before = audit(env.database, "job-1")
    assert slot.acquire()  # another upload is decoding
    try:
        busy = env.post(path)
    finally:
        slot.release()
    assert busy.status_code == 503
    assert busy.json()["error"]["details"] == {"reason": "evidence_processing_busy"}
    assert "Traceback" not in busy.text and "ImageProcessingBusy" not in busy.text
    assert reads == []  # a waiting request never holds the raw bytes
    row = _row(env.database, upload_id)
    assert (row.status, row.completion_attempts, row.last_failure_reason) == ("pending", 0, None)
    assert audit(env.database, "job-1") == before and _raw(upload_id) in env.storage.objects

    assert env.post(path).json()["upload"]["status"] == "verified"  # the retry succeeds
    assert slot.acquire(blocking=False)  # and the slot was released again
    slot.release()


@pytest.mark.parametrize("sample", ["apng_14000", "apng_10000", "repeated_exif_1mb"])
def test_the_confirmed_attack_samples_are_rejected_through_the_route(env: Env, sample: str) -> None:
    from tests.test_evidence_processing import _apng_claiming, _png_with_repeated_exif

    data = {"apng_14000": lambda: _apng_claiming(14_000, 14_000), "apng_10000": lambda: _apng_claiming(10_000, 10_000),
            "repeated_exif_1mb": lambda: _png_with_repeated_exif(1_000_000)}[sample]()
    add_job(env.database, "job-1")
    upload_id, path = _start(env, data=data, content_type="image/png")
    started = time.perf_counter()
    done = env.post(path)
    assert time.perf_counter() - started < 5
    assert done.status_code == 200, done.text
    assert (done.json()["upload"]["status"], done.json()["upload"]["rejected_reason"]) == ("rejected", "image_too_large")
    assert set(env.storage.objects) == {_raw(upload_id)}  # quarantined, nothing stored as evidence
