"""Phase 2.5E: operational commands for evidence storage (run by hand or as
Azure Container Apps Jobs — nothing here is scheduled).

    python -m app.evidence.ops lifecycle-policy [--container C …]   # the account's lifecycle policy (JSON)
    python -m app.evidence.ops check-policy FILE [--container C …]  # refuse a policy that could reach evidence
    python -m app.evidence.ops azure-smoke                 # prove the configured identity can use storage
    python -m app.evidence.ops integrity-check [--limit N] [--after-id ID]  # read-only re-verification
    python -m app.evidence.ops integrity-check --resume [--limit N] [--max-minutes M]  # scheduled: stored cursor
    python -m app.evidence.ops cleanup-raw --confirm [--batch N] [--max-minutes M]  # bounded raw cleanup

Settings come from the environment / `.env` exactly as for the API. No
command prints a signed URL, key or token; `azure-smoke` touches only
`incoming/_smoke/…` objects and removes them.

Phase 2.6 — fit for a scheduled job (nothing is scheduled here):
- `cleanup-raw` holds a database lease (`maintenance_locks`) for its run, so
  two runs never overlap; a second run exits 3 without touching anything. It
  stops after `--max-minutes` (the lease outlasts that by `LEASE_MARGIN`)
  and reports `more_due` when work remains. It never deletes verified
  evidence (`evidence/…`): only raw holding-area objects.
- Each run prints one JSON report (run id, start/end, counts) and exits
  0 done · 1 problems to look at (storage outage, refused rows, integrity
  mismatches) · 2 not confirmed · 3 another cleanup run holds the lease.
- `integrity-check` is read-only. With `--after-id` (manual) it needs no
  lease. Phase 2.7.1: with `--resume` (scheduled) it continues from the
  stored cursor (`maintenance_cursors`) under the `evidence-integrity-check`
  lease, moves the cursor only past objects it actually compared, and starts
  a new pass once a pass reaches the end (`pass_completed`)."""

import argparse
import json
import sys
import urllib.error
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.config import Settings, get_settings
from app.core.request_context import with_run_id
from app.evidence.lifecycle import azure_lifecycle_policy, check_azure_lifecycle_policy, cleanup_raw_uploads
from app.evidence.service import EvidenceLimits
from app.evidence.storage import INCOMING_PREFIX, EvidenceStorageUnavailable

SMOKE_PREFIX = f"{INCOMING_PREFIX}_smoke/"
# Upper bounds for one run: each item costs a storage read (integrity) or a
# storage delete plus a commit (cleanup); a larger backlog takes more runs.
MAX_INTEGRITY_LIMIT = 10_000
MAX_CLEANUP_BATCH = 1_000
MAX_CLEANUP_MINUTES = 30
CLEANUP_LOCK = "evidence-cleanup-raw"
MAX_INTEGRITY_MINUTES = 60
INTEGRITY_LOCK = INTEGRITY_CURSOR = "evidence-integrity-check"
LEASE_MARGIN = timedelta(minutes=10)  # the lease outlives the run's own time budget by this much

EXIT_OK, EXIT_PROBLEMS, EXIT_NOT_CONFIRMED, EXIT_LOCKED = 0, 1, 2, 3


def _bounded(maximum: int):  # type: ignore[no-untyped-def]
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{raw!r} is not a whole number") from None
        if not 1 <= value <= maximum:
            raise argparse.ArgumentTypeError(f"must be between 1 and {maximum}")
        return value
    return parse


def _http(method: str, url: str, data: bytes | None = None, headers: dict[str, str] | None = None) -> int:
    """Status code only — the URL and response body are never printed."""
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - https signed URL
            response.read()
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def azure_smoke(settings: Settings) -> dict[str, Any]:
    """With the CONFIGURED credential (Managed Identity in Azure): obtain a
    user delegation key, upload through a create-only link, read back,
    confirm anonymous access is refused, delete. Returns a report; raises
    nothing for a failed check (the report says which)."""
    from app.evidence.azure_blob import build_azure_blob_storage

    if settings.evidence_storage_provider != "azure_blob":
        return {"ok": False, "error": "EVIDENCE_STORAGE_PROVIDER is not azure_blob"}
    storage = build_azure_blob_storage(settings)
    key = f"{SMOKE_PREFIX}{uuid4().hex}"
    payload = b"ecohomely-evidence-smoke " + uuid4().hex.encode()
    checks: dict[str, Any] = {"credential": settings.evidence_azure_credential, "container": settings.evidence_azure_container}
    try:
        expires = datetime.now(UTC) + timedelta(minutes=5)
        upload = storage.signed_upload(key, content_type="application/octet-stream", max_bytes=1024, expires_at=expires)
        checks["delegation_key_and_upload_link"] = True
        checks["put_with_link_status"] = _http("PUT", upload.url, payload, upload.headers)
        checks["overwrite_with_create_only_link_status"] = _http("PUT", upload.url, b"x", upload.headers)
        checks["read_back_matches"] = storage.read(key, max_bytes=1024) == payload
        checks["read_with_upload_link_status"] = _http("GET", upload.url)
        checks["anonymous_read_status"] = _http("GET", upload.url.split("?", 1)[0])
        read = storage.signed_read(key, expires_at=expires, filename="smoke.bin", content_type="application/octet-stream")
        checks["read_link_status"] = _http("GET", read)
        storage.delete(key)
        checks["deleted"] = storage.head(key) is None
    except EvidenceStorageUnavailable as error:
        checks["storage_unavailable_during"] = str(error)
    finally:
        try:
            storage.delete(key)
        except EvidenceStorageUnavailable:
            pass
    checks["ok"] = (checks.get("put_with_link_status") == 201
                    and checks.get("overwrite_with_create_only_link_status") == 409
                    and checks.get("read_back_matches") is True
                    and checks.get("read_with_upload_link_status") == 403
                    and checks.get("anonymous_read_status") in (401, 403, 404, 409)
                    and checks.get("read_link_status") == 200
                    and checks.get("deleted") is True)
    return checks


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


@with_run_id
def run_cleanup_raw(database: Any, storage: Any, limits: EvidenceLimits, *, run_id: str, batch: int,
                    max_minutes: int, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                    monotonic: Callable[[], float] = time.monotonic) -> tuple[int, dict[str, Any]]:
    """One bounded, non-overlapping raw cleanup run: (exit code, JSON report)."""
    from app.maintenance.lock import acquire, holder_of, release

    started = clock()  # run_id: the lease holder (`with_run_id`)
    report: dict[str, Any] = {"command": "cleanup-raw", "run_id": run_id, "started_at": _iso(started),
                              "batch": batch, "max_minutes": max_minutes}
    budget = timedelta(minutes=max_minutes)
    if not acquire(database.engine, CLEANUP_LOCK, run_id, now=started, ttl=budget + LEASE_MARGIN):
        held = holder_of(database.engine, CLEANUP_LOCK)
        report.update(status="skipped_locked", held_by=held[0] if held else None,
                      lease_expires_at=_iso(held[1]) if held else None, finished_at=_iso(clock()))
        return EXIT_LOCKED, report
    deadline = monotonic() + budget.total_seconds()
    try:
        with database.session_factory() as session:
            result = cleanup_raw_uploads(session, storage, now=started, limits=limits, batch=batch,
                                         keep_going=lambda: monotonic() < deadline)
    finally:
        release(database.engine, CLEANUP_LOCK, run_id)
    problems = result.storage_unavailable or bool(result.refused)
    report.update(status="problems" if problems else "ok", expired=result.expired, deleted=result.deleted,
                  refused=result.refused, storage_unavailable=result.storage_unavailable,
                  more_due=result.more_due, finished_at=_iso(clock()))
    return (EXIT_PROBLEMS if problems else EXIT_OK), report


@with_run_id
def run_integrity_check(database: Any, storage: Any, *, run_id: str, limit: int, max_minutes: int,
                        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                        monotonic: Callable[[], float] = time.monotonic) -> tuple[int, dict[str, Any]]:
    """One scheduled, resumable integrity run: (exit code, JSON report).

    The cursor is the last object COMPARED. It moves only after the check,
    and only to an object this run compared, so an interrupted run (time
    budget, storage outage, crash) never skips one: the next run resumes
    right after the last compared object, or, after a crash, re-checks the
    same range. A run that reaches the end completes the pass and the next
    run starts a new one from the beginning."""
    from app.evidence.verifier import integrity_check
    from app.maintenance import cursor
    from app.maintenance.lock import acquire, holder_of, release

    started = clock()  # run_id: the lease holder (`with_run_id`)
    report: dict[str, Any] = {"command": "integrity-check", "mode": "resume", "run_id": run_id,
                              "started_at": _iso(started), "limit": limit, "max_minutes": max_minutes}
    budget = timedelta(minutes=max_minutes)
    if not acquire(database.engine, INTEGRITY_LOCK, run_id, now=started, ttl=budget + LEASE_MARGIN):
        held = holder_of(database.engine, INTEGRITY_LOCK)
        report.update(status="skipped_locked", held_by=held[0] if held else None,
                      lease_expires_at=_iso(held[1]) if held else None, finished_at=_iso(clock()))
        return EXIT_LOCKED, report
    deadline = monotonic() + budget.total_seconds()
    try:
        before = cursor.read(database.engine, INTEGRITY_CURSOR)
        with database.session_factory() as session:
            result = integrity_check(session, storage, limit=limit, after_id=before.position,
                                     keep_going=lambda: monotonic() < deadline)
        now = clock()
        pass_started = before.pass_started_at or (started if before.position is None else None)
        if result.reached_end:
            after = cursor.CursorState(None, None, now)  # pass complete: the next run starts a new one
        elif result.last_checked_id is not None:
            after = cursor.CursorState(result.last_checked_id, pass_started, before.last_pass_completed_at)
        else:
            after = cursor.CursorState(before.position, before.pass_started_at, before.last_pass_completed_at)
        cursor.save(database.engine, INTEGRITY_CURSOR, after, now=now, run_id=run_id)
    finally:
        release(database.engine, INTEGRITY_LOCK, run_id)
    problems = bool(result.mismatched_upload_ids) or result.storage_unavailable
    report.update(status="problems" if problems else "ok", checked=result.checked,
                  mismatched_upload_ids=result.mismatched_upload_ids, last_checked_id=result.last_checked_id,
                  storage_unavailable=result.storage_unavailable, cursor_before=before.position,
                  cursor_after=after.position, pass_completed=result.reached_end,
                  more_due=not result.reached_end, finished_at=_iso(clock()))
    return (EXIT_PROBLEMS if problems else EXIT_OK), report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.evidence.ops", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    policy = sub.add_parser("lifecycle-policy")
    policy.add_argument("--container", action="append", help="evidence container(s); default: the configured one")
    check = sub.add_parser("check-policy")
    check.add_argument("file", type=Path, help="output of `az storage account management-policy show`")
    check.add_argument("--container", action="append", help="evidence container(s); default: the configured one")
    sub.add_parser("azure-smoke")
    integrity = sub.add_parser("integrity-check")
    integrity.add_argument("--limit", type=_bounded(MAX_INTEGRITY_LIMIT), default=1000)
    position = integrity.add_mutually_exclusive_group()
    position.add_argument("--after-id", help="resume after this upload id (the previous run's last_checked_id)")
    position.add_argument("--resume", action="store_true",
                          help="scheduled mode: continue from the stored cursor, under a lease")
    integrity.add_argument("--max-minutes", type=_bounded(MAX_INTEGRITY_MINUTES), default=30,
                           help="--resume only: stop after this long (the cursor keeps the progress)")
    cleanup = sub.add_parser("cleanup-raw")
    cleanup.add_argument("--confirm", action="store_true", help="required: deletes raw holding-area objects")
    cleanup.add_argument("--batch", type=_bounded(MAX_CLEANUP_BATCH), default=200)
    cleanup.add_argument("--max-minutes", type=_bounded(MAX_CLEANUP_MINUTES), default=10,
                         help="stop deleting after this long (work left is reported as more_due)")
    args = parser.parse_args(argv)

    settings = get_settings()
    _configure_cli_logging(settings)
    limits = EvidenceLimits.from_settings(settings)
    containers = tuple(getattr(args, "container", None) or [settings.evidence_azure_container])
    if args.command == "lifecycle-policy":
        rules = [rule for c in containers for rule in azure_lifecycle_policy(c, limits)["rules"]]
        print(json.dumps({"rules": rules}, indent=2))
        return 0
    if args.command == "check-policy":
        document = json.loads(args.file.read_text(encoding="utf-8"))
        policy = document.get("policy", document)  # `az … show` wraps it in {"policy": …}
        try:
            check_azure_lifecycle_policy(policy, containers, limits)
        except ValueError as error:
            print(f"REFUSED: {error}")
            return 1
        print(f"OK: {len(policy.get('rules', []))} rule(s) act only on raw holding areas and outlast the app.")
        return 0
    if args.command == "azure-smoke":
        report = azure_smoke(settings)
        print(json.dumps(report, indent=2))
        return 0 if report.get("ok") else 1

    from app.db.session import Database
    from app.evidence.azure_blob import build_azure_blob_storage
    from app.evidence.verifier import integrity_check

    if settings.evidence_storage_provider != "azure_blob":
        print("EVIDENCE_STORAGE_PROVIDER is not azure_blob; nothing to do.")
        return 1
    if args.command == "cleanup-raw" and not args.confirm:
        print("cleanup-raw deletes raw holding-area objects; re-run with --confirm.")
        return EXIT_NOT_CONFIRMED
    storage = build_azure_blob_storage(settings)
    database = Database(settings.database_url)
    try:
        if args.command == "integrity-check" and args.resume:
            code, integrity_report = run_integrity_check(database, storage, limit=args.limit,
                                                         max_minutes=args.max_minutes)
            print(json.dumps(integrity_report, indent=2))
            return code
        if args.command == "integrity-check":
            started = datetime.now(UTC)
            with database.session_factory() as session:
                report = integrity_check(session, storage, limit=args.limit, after_id=args.after_id)
            problems = bool(report.mismatched_upload_ids) or report.storage_unavailable
            print(json.dumps({"command": "integrity-check", "started_at": _iso(started),
                              "finished_at": _iso(datetime.now(UTC)), "status": "problems" if problems else "ok",
                              "checked": report.checked, "mismatched_upload_ids": report.mismatched_upload_ids,
                              "last_checked_id": report.last_checked_id,
                              "more_due": report.checked == args.limit,
                              "storage_unavailable": report.storage_unavailable}, indent=2))
            return EXIT_PROBLEMS if problems else EXIT_OK
        code, cleanup_report = run_cleanup_raw(database, storage, limits, batch=args.batch,
                                               max_minutes=args.max_minutes)
        print(json.dumps(cleanup_report, indent=2))
        return code
    finally:
        database.dispose()



def _configure_cli_logging(settings: Any) -> None:
    """Instant Cycle 6 WS3: LOG_FORMAT applies to this command too (logs on
    stderr; the JSON report on stdout is unchanged)."""
    from app.core.logging import configure_logging

    configure_logging(getattr(settings, "log_level", "INFO"), getattr(settings, "log_format", "text"), service="cli",
                      environment=getattr(settings, "app_env", None),
                      deployment=getattr(settings, "deployment_env", None))


if __name__ == "__main__":
    sys.exit(main())
