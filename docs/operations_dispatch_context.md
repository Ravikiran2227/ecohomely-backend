# Operations Dispatch Decision Context (Module 48)

**A read-only explanation of what dispatch would decide for one job. It
dispatches nothing: no offer, assignment, status change, expiry, lock or
event.**

Code:

- `app/dispatch/service.py`: `DispatchService.dispatch_context`,
  `is_dispatchable`, `DispatchContext`, `NOT_DISPATCHABLE_MESSAGE` (new).
  Two private lookups (`_last_closed_unaccepted`, `_pending_offers`) were
  extracted from `reconcile` / `load_dispatchable_job` so both paths share
  them. The write behaviour is unchanged.
- `app/dispatch/operations_router.py`: the route (new).
- `app/main.py`: mounts it with the other dev/operations routers.

Tests: `tests/test_operations_dispatch_context.py`. No model, table,
migration, job status, exclusion reason or event type was added.

Management UI: `ecohomely-admin`, Job details → **Dispatch context** (see
§8 and `ecohomely-admin/docs/operations_dispatch_context.md`).

## 1. Purpose

Observe → Understand → Decide → Act. Module 47 lets Operations see a job
and its history. Module 48 lets them understand the backend's dispatch
decision for the job before any dispatch action exists:

1. Can the job enter dispatch now?
2. If not, why not?
3. Which operational facts are relevant (status, assignment, pending
   offers, territory, service window)?
4. If candidates are evaluated, how are they ranked?
5. Which existing exclusion reason applies to each excluded worker?

## 2. Endpoint

| Method | Path | Query |
|---|---|---|
| GET | `/api/v1/dev/operations/jobs/{job_id}/dispatch-context` | optional `workforce_type` (`employee` / `vendor_worker`) |

- 200 with the context.
- 404 `not_found` for an unknown job.
- 422 `validation` for an invalid `workforce_type`.
- 405 for any other method.

Like every `/dev/operations` route, it is mounted only when dev auth is
active.

### Why not the existing preview?

`POST /api/v1/dev/dispatch/jobs/{id}/preview` calls
`load_dispatchable_job`, which runs `reconcile` first. `reconcile` expires
due PENDING offers, reopens stale OFFERED jobs (recording
`dispatch_reopened` events) and **commits**. A screen that only displays
information must not do that, so the Management UI never calls the
preview. The preview and `offer_job` are unchanged and keep their
transaction and reconcile behaviour.

## 3. Response contract

```json
{
  "job_id": "job-1005",
  "job_status": "ready_for_dispatch",
  "assigned_worker_id": null,
  "service_category": "Cleaning",
  "territory_id": null,
  "scheduled_at": "2026-10-09T14:00:00+00:00",
  "estimated_duration_minutes": 120,
  "evaluated_at": "2026-10-08T11:01:21.349663+00:00",
  "workforce_type": null,
  "dispatchable": true,
  "reason": null,
  "pending_offers": [],
  "reconciliation_pending": false,
  "candidates": [
    {
      "rank": 1, "worker_id": "w-1001", "workforce_type": "vendor_worker", "worker_active": true,
      "eligibility_status": "eligible", "eligibility_reason": "Active skill and approved qualification on file.",
      "training_status": "approved", "availability_status": "available", "is_available": true,
      "max_capacity": 3, "current_workload": 2, "has_capacity": true, "territory_covered": null,
      "exclusion_reasons": [], "scheduled_at_start": true, "schedule_covers_window": true
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `job_status`, `assigned_worker_id` | The job as stored. These are two of the guard's three inputs. |
| `service_category`, `territory_id`, `scheduled_at`, `estimated_duration_minutes` | What candidates are evaluated against: service, territory filter, and the service window `[scheduled_at, + duration)`. |
| `evaluated_at` | The server time used for every time-based result. |
| `workforce_type` | The optional operator filter, as in the preview. `null` means no filter. |
| `dispatchable` | The existing job guard (§4). |
| `reason` | `null` when dispatchable. Otherwise the existing dispatch conflict message, `"This job is not available for dispatch."`. |
| `pending_offers` | The job's PENDING offers as stored, in the existing `OfferResponse` shape, plus `due` (past `expires_at` but not yet expired). These are the guard's third input. |
| `reconciliation_pending` | `true` when `reconcile` has work it would do on the next dispatch write: a due PENDING offer, or an unassigned OFFERED job it would reopen (§6). |
| `candidates` | `null` when not dispatchable, because the preview evaluates no candidate for such a job either. Otherwise every worker in the existing ranked order. |

A candidate is the preview's `CandidateResponse`, field for field. It adds
only `scheduled_at_start` and `schedule_covers_window`, which `Candidate`
already computed (Modules 36/37). `null` means the schedule was not
evaluated. An empty `exclusion_reasons` means the worker can receive the
job. This is the same rule `offer_job` uses to pick a worker.

## 4. Decision logic reused (not re-implemented)

| Concern | Reused code |
|---|---|
| Job guard | `is_dispatchable(job, pending_offers)`: READY_FOR_DISPATCH, unassigned, no PENDING offer. Extracted from `load_dispatchable_job`, which now calls it too; `offer_job` re-checks the same three conditions at the write. |
| Candidate evaluation | `DispatchService.find_candidates` → `evaluate_candidates`, unchanged |
| Eligibility / skills / training | `eligibility_for` |
| Availability | `availability_for` |
| Capacity / workload | `capacity_for` / `workload_for` (derived; live PENDING offers only) |
| Territory | `coverage_for` |
| Schedule | `window_coverage` (Modules 36/37); `scheduled_off` / `schedule_insufficient` decided in `evaluate_candidates` |
| Previously offered | `find_candidates`: the job's REJECTED / EXPIRED offers |
| Ranking | `rank_candidates` → `foundation_rank`, unchanged: active → eligible → available → capacity → lower workload → `worker_id` |

Tests check that the candidates are identical to the preview's candidates,
field for field and in the same order, with and without a workforce
filter. They also check that the context's `dispatchable` matches the
preview's 200/409 for every seeded job.

**Gap reported (not filled):** the backend has no job-level reason
taxonomy. `load_dispatchable_job` raises a single 409 with
`current_status`. No reason codes were invented. The context returns that
same message plus the guard's three inputs (`job_status`,
`assigned_worker_id`, `pending_offers`) as facts. A reason taxonomy, if
wanted, needs a decision first.

## 5. Exclusion reasons

These are the existing `ExclusionReason` values, unchanged and in
evaluation order: `worker_inactive`, `workforce_type_not_requested`,
`previously_offered`, `territory_not_covered`, `not_eligible` /
`skill_inactive` / `training_required`, `availability_not_set`,
`unavailable`, `capacity_not_set`, `at_capacity`, `scheduled_off`,
`schedule_insufficient`.

`availability_not_set` and `capacity_not_set` were not in the module
brief's list, but they exist in the service, so they are returned and
labelled as well.

## 6. Read-only guarantee

`dispatch_context` and the route only SELECT:

- no `reconcile`, `expire_due_offers_for_job` or `reopen_for_dispatch`. A
  due offer stays PENDING and is reported with `due: true`;
- no `require_capacity` or `lock_worker`. Module 45 locking is untouched
  because the read path takes no lock;
- no offer, job update or event, and no availability, capacity or schedule
  write.

The request session's end-of-request commit has nothing to flush.

Because reconcile is not applied, the context describes the job **as
stored**. When `reconciliation_pending` is true, the next dispatch write
will reconcile first and may decide differently. For example, a job whose
only offer is past its expiry shows as not dispatchable here, but becomes
dispatchable once a write path expires that offer. This is reported, never
simulated.

Tested: SQL capture shows SELECT statements only (also with every seeded
offer due, and over 5 repeated GETs). A full snapshot of jobs, offers,
events, availability, capacity and schedules is unchanged. A due
dispatched offer stays PENDING and the job stays OFFERED with no event,
while the existing preview, as a control, does expire and reopen it. With
`lock_worker` patched to fail, the endpoint still succeeds.

## 7. Authorization

The existing `OperationsActor` (`dev-operations:<operator_id>`) is required.

| Caller | Result |
|---|---|
| operations | 200 |
| worker (vendor or employee) | 403 `forbidden` |
| customer, including the job's own customer | 403 `forbidden` |
| quality reviewer | 403 `forbidden` |
| no token, unrecognised or empty token | 401 `unauthorized` |

No candidate data appears in any error body.

## 8. UI behaviour (Management App)

Job details shows a **Dispatch context** card between the job cards and
**Event history**:

- **Readiness:** a Dispatchable / Not dispatchable pill.
- **Facts:** the current job status (label plus raw value), the decision
  (the backend's reason), the assigned worker, the territory filter, the
  evaluation time and any workforce filter.
- **Pending offers:** listed with a "Past expiry, not yet expired" tag when
  `due` is true.
- **Housekeeping notice:** shown when `reconciliation_pending` is true.
- **Candidate summary:** "N workers evaluated · M can receive this job · K
  excluded".
- **Ranked table:** in the backend's order. Columns: Rank, Worker,
  Decision, Workforce, Eligibility, Availability, Workload / max,
  Territory, Schedule. Each exclusion shows a readable label and the exact
  code.
- **Exclusion reasons legend:** explains each reason present.

States:

- loading;
- error with Retry. The job and its history stay visible;
- not dispatchable: "No candidates were evaluated";
- dispatchable with no receivable worker: a genuine empty state, with the
  excluded workers still listed;
- no workers at all: an empty state.

A 2xx body that doesn't match the contract becomes the error state.

The page's existing **Refresh** reloads the context. There is no polling.
The UI calls only GET. It never calls `/dev/dispatch/*`, and it has no
action controls.

## 9. Limitations

- **Stored state, not reconciled state.** See §6 and
  `reconciliation_pending`.
- **No job-level reason codes.** See the gap in §4.
- **No workforce filter in the UI.** The endpoint supports
  `?workforce_type=`, but the UI doesn't send it.
- **All workers are evaluated.** Candidates are not paged, the same as the
  preview. Eligibility, availability, capacity and territory are
  batch-loaded. `window_coverage` is read once per worker, as the existing
  evaluator does, so this is O(workers) small queries.
- **Development-only route.** Like all operations routes, it exists only
  under dev auth.
- **Candidate names are not included.** The preview contract carries no
  worker names.

## 10. Intentionally excluded

Dispatch, offer, assign, reassign, release, unassign, reject, cancel or
expire actions, from either the endpoint or the UI. There are no new job
statuses (for example `REASSIGNMENT_REQUIRED` or `INCIDENT_HOLD`) and no
new exclusion reasons. The scoring, ranking, locking, dispatch
transaction, offer creation, acceptance and release are unchanged. There
is no caching or polling. Actions belong to a later module.
