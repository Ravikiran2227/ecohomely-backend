# Phase 2.6 — backend workflow completion (local only)

Nothing here was deployed, scheduled or provisioned. `RE_CLEAN_WORKFLOW_ENABLED`
and `EVIDENCE_STORAGE_REQUIRED` stay off. Verified against SQLite and the
disposable PostgreSQL (port 55432) only; no Azure, Firebase or Entra.

## 1. Refused evidence reads are audited (migration 0019)

Before: only issued reads (`signed_read_issued`) were audited; refusals left
no trace. Now a read refused to an **authenticated principal of the route's
role** is recorded. Authorization is unchanged: the same checks run in the same
order and return the same status and body.

| Refusal | Status | Recorded |
| --- | --- | --- |
| Worker asks for another worker's job | 403 | `signed_read_denied` on that job, reason `not_assigned_worker` |
| Reviewer asks for a job without a quality review | 404 | `signed_read_denied`, `outside_review_scope` |
| Evidence id that is not this job's (another job's or none) | 404 | `signed_read_denied` on the **path's** job, `evidence_not_found`, **no evidence id** |
| Evidence without a stored, verified photo (`mock://…`) | 409 | `signed_read_denied`, `evidence_not_viewable`, with this job's evidence id |
| Unknown job id | 404 | `app.evidence.access` warning only (the audit table references jobs) |
| Authenticated, but without the route's role (Operations ↔ Quality Reviewer) | 403 | `app.auth.access` warning (principal, required role, method, path) — refused before any job is read, so not a job event |
| No / invalid credentials, customer token | 401 | nothing (no identity) |

- **No cross-job data.** The row goes on the job in the request path. For
  evidence that belongs to another job, nothing about that job is stored (no
  evidence id, no row on the other job). `details` holds only
  `{"reason", "status"}`.
- **Independent of the request.** The refusal raises an error, which rolls
  back the request's transaction, so the denial row is committed in its own
  short transaction (`service.record_denied_read`).
- **Audit failures.** If the denial row cannot be written, the failure is
  logged (`Could not record a denied signed read`) and the read **stays
  refused** with the same response. If an **issued** read's audit cannot be
  written, the request fails (500) and **no link is returned**.
- Logs never contain a URL, storage key or token.
- Migration `0019_access_denials_maint_locks` adds the action and the
  `maintenance_locks` table. Downgrade is refused while a
  `signed_read_denied` row exists, and an offline downgrade is refused.

Tests: `tests/test_evidence_access_denials.py`,
`tests/test_access_denials_migration.py`.

## 2. Maintenance runs fit for a scheduled job

`python -m app.evidence.ops cleanup-raw --confirm [--batch 1-1000] [--max-minutes 1-30]`

- **No overlap.** A run holds the `maintenance_locks` lease
  `evidence-cleanup-raw`. A second run exits **3** (`status:
  skipped_locked`, who holds it, until when) and touches nothing. The lease
  is released when the run ends, including on failure. A crashed run's lease
  expires `--max-minutes` + 10 minutes after it started.
- **Bounded.** At most `--batch` rows per run, and it stops once
  `--max-minutes` has passed. Each deletion is already committed, so
  stopping is clean. `more_due: true` means run again.
- **Idempotent.** Every step re-checks the row's committed state; a repeat
  run with nothing due deletes nothing.
- **Never verified evidence.** Only raw holding-area objects
  (`incoming/{job}/{upload}`) are touched (unchanged rules).
- **Observable.** One JSON report per run: `run_id`, `started_at`,
  `finished_at`, `status`, counts, `more_due`. Exit codes: 0 done ·
  1 problems (storage outage, refused rows) · 2 not confirmed · 3 locked.

`integrity-check [--limit 1-10000] [--after-id ID]` is read-only and takes
no lease. Its report adds `started_at`, `finished_at`, `status` and
`more_due` (a full `--limit` — resume with `--after-id <last_checked_id>`).

Tests: `tests/test_maintenance_runs.py`, `tests/test_evidence_ops.py`.

### Proposed scheduling (not created — needs approval and staging resources)

**Superseded by `docs/phase2_7_maintenance_operations.md`** (full design: schedules, failure handling, alerting, coverage). The first sketch is kept below for reference.

Azure Container Apps Jobs, same image and managed identity as the API:

| Job | Trigger | Command | Settings |
| --- | --- | --- | --- |
| raw cleanup | `Schedule`, hourly (`0 * * * *`) | `python -m app.evidence.ops cleanup-raw --confirm --batch 500 --max-minutes 15` | parallelism 1, replica completion count 1, replica timeout 1800 s, retry limit 0 (the next run retries); alert on exit ≠ 0 except 3 |
| integrity check | `Schedule`, daily (`30 2 * * *`) | `python -m app.evidence.ops integrity-check --limit 10000` | parallelism 1, replica timeout 3600 s, retry limit 0; alert on exit 1; a full `--limit` (`more_due`) needs a resume strategy (owner decision on coverage per day) |

The lease (not the scheduler) is what prevents overlap, so a manual run
during a scheduled one is safe.

## 3. Not built — blocked by missing decisions

| Area | What exists | Missing decision(s) |
| --- | --- | --- |
| Incident / safety reporting API | Worker App model only: a worker creates (`reported`) and appends notes; status changes and escalation are "backend-owned". No backend code, no status rules | Recipient(s) of a report and how they are alerted for `critical`/`high`; which roles may change status, and the allowed transitions; whether an incident pauses the job (no such job status exists); retention of incident evidence |
| Scope change API | Worker App model only; the Worker contract says no pricing data is exchanged | Approver(s) (customer, Operations, both) and the order; effect on duration/schedule/dispatch; any price effect; what happens to the job on rejection |
| Issue close without re-clean (D19) | D19 decided: auditable reason, never a quality pass | U5: which role (Operations, Quality Reviewer, both); allowed while a follow-up is IN_PROGRESS, and what happens to that follow-up |
| Follow-up withdrawal | No cancel status exists for a follow-up | U5: who may withdraw a not-yet-dispatched follow-up, and the resulting state (would need a new status or a delete rule) |
| Earnings | D8 decided: a backend ledger must control earnings; no ledger or policy exists in code | U8: amounts, commissions, deductions, payout timing, treatment of the original visit and the re-clean worker |

No route, status, approver, recipient, price, schedule or pausing rule was
added for any of these.
