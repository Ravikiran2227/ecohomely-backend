"""Phase 2.7.1: the scheduled, resumable integrity check (`ops integrity-check --resume`).

The stored cursor is the last object COMPARED, so no run — bounded, out of
time, hit by a storage outage, crashed or retried — ever skips an object;
a completed pass starts a new one. Read-only throughout. SQLite and the
disposable PostgreSQL; storage is the in-memory test double (no Azure)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.db.session import Database
from app.evidence import ops
from app.evidence.models import EvidenceUpload, UploadStatus
from app.evidence.processing import process_image
from app.evidence.storage import evidence_key, incoming_key
from app.maintenance import cursor
from app.maintenance.lock import acquire, holder_of
from tests.evidence_fakes import InMemoryEvidenceStorage, jpeg_bytes
from tests.test_evidence_lifecycle import WORKER_ID, add_job, database  # noqa: F401 - fixture

T0 = datetime(2030, 1, 3, 4, 30, tzinfo=UTC)
IDS = [f"eup-{n:02d}" for n in range(1, 8)]  # 7 verified objects, checked in id order


def _add_verified(db: Database, storage: InMemoryEvidenceStorage, upload_id: str, red: int) -> None:
    """A verified upload with its processed JPEG in storage (as the server stores it)."""
    processed = process_image(jpeg_bytes(color=(red, 255 - red, (red * 7) % 256)), declared_content_type="image/jpeg",
                              max_bytes=10_000_000)
    key = evidence_key("job-1", upload_id)
    storage.objects[key] = (processed.jpeg, "image/jpeg")  # type: ignore[union-attr]
    with db.session_factory() as session, session.begin():
        session.add(EvidenceUpload(
            id=upload_id, job_id="job-1", worker_id=WORKER_ID, evidence_type="after",
            client_upload_id=f"c-{upload_id}", status=UploadStatus.VERIFIED.value,
            declared_content_type="image/jpeg", declared_size_bytes=1000,
            incoming_key=incoming_key("job-1", upload_id), storage_key=key, content_type="image/jpeg",
            size_bytes=processed.size_bytes, width_px=processed.width_px,  # type: ignore[union-attr]
            height_px=processed.height_px, sha256=processed.sha256,  # type: ignore[union-attr]
            source_sha256=processed.source_sha256, source_format="JPEG",  # type: ignore[union-attr]
            expires_at=T0, verified_at=T0))


@pytest.fixture
def store(database: Database) -> tuple[Database, InMemoryEvidenceStorage]:
    storage = InMemoryEvidenceStorage(is_real=True)
    add_job(database, "job-1")
    for n, upload_id in enumerate(IDS):
        _add_verified(database, storage, upload_id, 10 + n * 33)
    return database, storage


def _run(db: Database, storage: InMemoryEvidenceStorage, *, limit: int = 3, **kwargs: Any) -> tuple[int, dict]:
    return ops.run_integrity_check(db, storage, limit=limit, max_minutes=kwargs.pop("max_minutes", 30),
                                   clock=lambda: T0, **kwargs)


def _reads(storage: InMemoryEvidenceStorage) -> list[str]:
    return [key.rsplit("/", 1)[-1].removesuffix(".jpg") for op, key in storage.calls if op == "read"]


def test_bounded_runs_cover_every_object_once_per_pass_then_start_again(store: Any) -> None:
    db, storage = store
    reports = [_run(db, storage)[1] for _ in range(3)]
    assert [r["checked"] for r in reports] == [3, 3, 1]
    assert [(r["cursor_before"], r["cursor_after"]) for r in reports] == [
        (None, "eup-03"), ("eup-03", "eup-06"), ("eup-06", None)]
    assert [r["pass_completed"] for r in reports] == [False, False, True]
    assert _reads(storage) == IDS  # each object exactly once, none skipped
    state = cursor.read(db.engine, ops.INTEGRITY_CURSOR)
    assert (state.position, state.last_pass_completed_at is not None) == (None, True)

    code, next_pass = _run(db, storage)
    assert code == ops.EXIT_OK and next_pass["cursor_before"] is None and next_pass["checked"] == 3
    assert _reads(storage)[len(IDS):] == IDS[:3]  # a new pass from the beginning


def test_a_storage_outage_never_moves_the_cursor_past_an_unchecked_object(store: Any) -> None:
    db, storage = store
    original = storage.read
    calls = {"n": 0}

    def flaky(key: str, *, max_bytes: int) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:  # the third object fails
            storage.available = False
            try:
                return original(key, max_bytes=max_bytes)
            finally:
                storage.available = True
        return original(key, max_bytes=max_bytes)

    storage.read = flaky  # type: ignore[method-assign]
    code, failed = _run(db, storage, limit=5)
    assert code == ops.EXIT_PROBLEMS and failed["storage_unavailable"] is True
    assert (failed["checked"], failed["cursor_after"], failed["pass_completed"]) == (2, "eup-02", False)

    del storage.read  # storage back: the retry resumes AT the object that failed
    code, retry = _run(db, storage, limit=5)
    assert code == ops.EXIT_OK and retry["cursor_before"] == "eup-02" and retry["checked"] == 5
    assert _reads(storage)[-5:] == IDS[2:]  # eup-03 … eup-07: nothing skipped


def test_a_run_out_of_time_keeps_its_progress_and_skips_nothing(store: Any) -> None:
    db, storage = store
    ticks = iter([0.0, 0.0, 0.0, 10_000.0])  # deadline; two objects; then out of time
    code, first = _run(db, storage, limit=5, max_minutes=1, monotonic=lambda: next(ticks, 10_000.0))
    assert code == ops.EXIT_OK and (first["checked"], first["cursor_after"], first["more_due"]) == (2, "eup-02", True)
    code, second = _run(db, storage, limit=10)
    assert second["cursor_before"] == "eup-02" and second["pass_completed"] is True
    assert sorted(_reads(storage)) == IDS


def test_a_crashed_run_moves_nothing_and_the_retry_rechecks_the_same_range(store: Any,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    db, storage = store
    _run(db, storage)  # cursor at eup-03

    def crash(*_: Any, **__: Any) -> Any:
        raise RuntimeError("process killed")

    import app.evidence.verifier as verifier
    real = verifier.integrity_check
    monkeypatch.setattr(verifier, "integrity_check", crash)
    with pytest.raises(RuntimeError):
        _run(db, storage)
    assert cursor.read(db.engine, ops.INTEGRITY_CURSOR).position == "eup-03"  # unchanged
    assert holder_of(db.engine, ops.INTEGRITY_LOCK) is None  # lease released
    monkeypatch.setattr(verifier, "integrity_check", real)
    _, retry = _run(db, storage)
    assert (retry["cursor_before"], retry["cursor_after"]) == ("eup-03", "eup-06")


def test_mismatches_are_reported_and_checked_objects_are_passed(store: Any) -> None:
    db, storage = store
    storage.tamper(evidence_key("job-1", "eup-02"), b"not the stored photo")
    code, report = _run(db, storage)
    assert code == ops.EXIT_PROBLEMS and report["mismatched_upload_ids"] == ["eup-02"]
    assert report["cursor_after"] == "eup-03"  # compared (and reported): the pass goes on
    with db.session_factory() as session:  # read-only: no status changed
        assert set(session.scalars(select(EvidenceUpload.status))) == {UploadStatus.VERIFIED.value}


def test_overlapping_runs_never_race_on_the_cursor(store: Any) -> None:
    db, storage = store
    assert acquire(db.engine, ops.INTEGRITY_LOCK, "run-elsewhere", now=T0, ttl=timedelta(minutes=30))
    code, report = _run(db, storage)
    assert code == ops.EXIT_LOCKED and report["status"] == "skipped_locked"
    assert _reads(storage) == [] and cursor.read(db.engine, ops.INTEGRITY_CURSOR).position is None


def test_objects_added_behind_the_cursor_are_covered_by_the_next_pass(store: Any) -> None:
    db, storage = store
    _run(db, storage)  # cursor at eup-03
    late = "eup-00"  # sorts before the cursor
    _add_verified(db, storage, late, 245)
    while not _run(db, storage)[1]["pass_completed"]:
        pass
    _run(db, storage)  # the next pass starts at the beginning
    assert late in _reads(storage)


def test_the_cli_refuses_resume_with_an_explicit_position() -> None:
    with pytest.raises(SystemExit) as refused:
        ops.main(["integrity-check", "--resume", "--after-id", "eup-1"])
    assert refused.value.code == 2
    with pytest.raises(SystemExit):
        ops.main(["integrity-check", "--resume", "--max-minutes", "0"])
