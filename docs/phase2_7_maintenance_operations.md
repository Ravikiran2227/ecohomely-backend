# Phase 2.7 — evidence maintenance: operational design

**Design only.** No job, schedule, alert or cloud resource was created. The
commands and their safety properties exist and are tested locally (Phase 2.6,
`tests/test_maintenance_runs.py`, `tests/test_evidence_ops.py`). Turning this
on needs the staging tier and owner decision J.

## 1. Commands

| Command | Effect | Destructive? | Lease |
| --- | --- | --- | --- |
| `python -m app.evidence.ops cleanup-raw --confirm --batch N --max-minutes M` | Expires stale pending uploads; deletes **raw holding-area objects only** (`incoming/{job}/{upload}`) for verified, rejected or expired uploads once their rules allow | Raw objects only; **never `evidence/…`** (the adapter also refuses) | `evidence-cleanup-raw` |
| `python -m app.evidence.ops integrity-check --limit N [--after-id ID]` | Re-reads verified objects and compares size and hash with the record | No (read-only; changes no status) | none needed |

No other maintenance operation exists. Retention deletion of verified
evidence is **not built** (decision G), and nothing here adds it.

## 2. Scheduling (proposed, Azure Container Apps Jobs)

Same image, managed identity and settings as the API, trigger type
`Schedule`:

| | cleanup-raw | integrity-check |
| --- | --- | --- |
| Cron (UTC) | `0 * * * *` (hourly) | `30 21 * * *` (03:00 IST, low traffic) |
| Command | `cleanup-raw --confirm --batch 500 --max-minutes 15` | `integrity-check --resume --limit 5000 --max-minutes 30` (see §6) |
| `parallelism` / `replicaCompletionCount` | 1 / 1 | 1 / 1 |
| `replicaTimeout` | 1800 s (> 15 min budget + 10 min lease margin) | 3600 s |
| `replicaRetryLimit` | 0 (the next hourly run is the retry) | 0 (the next daily run is the retry) |
| CPU / memory | 0.25 vCPU / 0.5 GiB | 0.25 vCPU / 0.5 GiB |

The raw cleanup's deadlines (quarantine 72 h, pending TTL, link TTL) are hours
long, so an hourly cadence is far inside them. A missed run only delays
deletion: the Azure lifecycle backstop (§5 of Phase 2.5C) still removes raw
blobs eventually.

## 3. Overlap prevention and bounds

- **cleanup-raw:** the `maintenance_locks` lease (database). A run that
  finds the lease held exits **3** at once and changes nothing. The lease
  lasts `--max-minutes` + 10 min, so a crashed run blocks others for at most
  that long. Rows are also locked one at a time, and each step re-checks
  committed state, so even an overlap that got past the lease could not
  double-delete or touch the wrong object.
- **integrity-check:** read-only, so overlap is harmless; `parallelism 1`
  keeps the load predictable.
- **Bounds:** `--batch` 1–1000, `--max-minutes` 1–30, `--limit` 1–10 000,
  all enforced when arguments are parsed. Work per run is therefore bounded
  by count and by time.

## 4. Failure handling and retries

| Situation | Behaviour | Exit | Action |
| --- | --- | --- | --- |
| Storage outage mid-run | Stops at the first failure (fail closed); completed deletions stay committed | 1 | Alert if it repeats (§5); the next run resumes |
| A row whose raw key isn't its own | Refused, never deleted, listed in `refused` | 1 | Investigate: data corruption or tampering |
| Database unavailable | Unhandled error before work; lease not taken, or released on the way out | ≠ 0 | Platform alert |
| Lease held | Nothing done | 3 | Normal if rare; alert if every run for > 2 h is 3 (a stuck holder) |
| Integrity mismatch | Reported in `mismatched_upload_ids`; nothing changed (such evidence already cannot pass review) | 1 | **Page**: a stored evidence object changed or vanished |
| Missing `--confirm` | Refused before any I/O | 2 | Job definition error |

Retries are **not** immediate: a scheduled job retried at once would hit the
same outage. The next scheduled run is the retry, and every run is
idempotent.

## 5. Structured run reports and alerting

Every run prints one JSON object to stdout, collected by Container Apps
into Log Analytics (`ContainerAppConsoleLogs_CL`). The fields:

- **cleanup-raw:** `command`, `run_id`, `started_at`, `finished_at`,
  `status` (`ok` | `problems` | `skipped_locked`), `batch`, `max_minutes`,
  `expired`, `deleted`, `refused`, `storage_unavailable`, `more_due`, and
  `held_by` / `lease_expires_at` when skipped.
- **integrity-check:** `command`, `started_at`, `finished_at`, `status`,
  `checked`, `mismatched_upload_ids`, `last_checked_id`,
  `storage_unavailable`, `more_due`.

No signed URL, storage key or token is ever printed (ids only).

Alerting requirements (owner decision J: the destination, e.g. an
Operations on-call channel):

1. **Critical (page):** any `integrity-check` with a non-empty
   `mismatched_upload_ids`; any `cleanup-raw` with a non-empty `refused`.
2. **Warning:** two consecutive `storage_unavailable`; `cleanup-raw`
   `more_due: true` for 6 consecutive runs (backlog growing faster than it
   drains); exit 3 for every run over 2 h.
3. **Missed run:** no `cleanup-raw` report for 3 h, or no `integrity-check`
   report for 36 h (Container Apps job execution history / Log Analytics
   query).

## 6. Integrity-check coverage target

Today a run checks `--limit` objects starting after `--after-id`. A
scheduled job has no stored cursor, so every run starts from the beginning
and re-checks the same first N objects. Two ways to get full coverage:

| Option | How | Needs |
| --- | --- | --- |
| **C1. Stored cursor — IMPLEMENTED (Phase 2.7.1)** | `integrity-check --resume`: `maintenance_cursors` row `evidence-integrity-check` (migration `0020`), under the `evidence-integrity-check` lease | — |
| C2. Full scan per run | `--limit` above the object count | Cost grows with the store; storage read egress every day |

Proposed target (to confirm under J): **every verified object re-checked at
least once every 7 days**. With C1, the daily `--limit` must be at least
`verified objects ÷ 7`; at 5000/day that covers 35 000 objects. Raise it, or
run twice a day, before the store grows past that.

## 7. What must be true before enabling

- Staging storage provisioned and the live Azure test and `azure-smoke` passed
  (Phase 2.5E). Not done.
- `alembic upgrade head` (includes `0019`) run as a one-off job against the
  staging database.
- `check-policy` run against the account's lifecycle policy.
- Decision J (cadence, alert destination, coverage target).

### 6a. The resume point (Phase 2.7.1)

- The cursor is the id of the last object **compared**. It is written once,
  after the check, by the lease holder only, so two runs never race on it.
- **No skipped evidence.** An object the run did not compare is never
  passed:
  - a storage outage stops at the failing object, and the cursor stays on the
    previous one;
  - the time budget (`--max-minutes`, 1–60) stops before the next object;
  - a crash writes nothing, so the retry re-checks the same range.
- **Mismatches.** A mismatched object counts as compared: it is reported (exit
  1, page) and the pass continues.
- **End of a pass.** A run that reaches the end completes the pass
  (`pass_completed: true`, `last_pass_completed_at`), resets the cursor, and the
  next run starts a new pass.
- **New objects.** Objects verified later with an id below the cursor are
  covered by the next pass (ids are random), so every object is checked
  within at most two passes of its verification.
- **Report fields** add `mode: resume`, `cursor_before`, `cursor_after` and
  `pass_completed`. A second run while one holds the lease exits 3.
- **Manual mode.** `--after-id` is unchanged (no lease, no cursor); it cannot
  be combined with `--resume`.

Tests: `tests/test_integrity_resume.py` (bounded passes, outage retry,
time stop, crash, mismatch, overlap, objects added behind the cursor).

