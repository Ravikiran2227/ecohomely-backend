# Pre-Assigned Schedule Unassignment (Module 42)

**Module 42 removes an explicitly invalid pre-assignment; it does not
choose or assign a replacement worker.**

> **Module 43 update:** `unassign_worker` now runs through the shared
> release operation (`app/jobs/release.py`). The gaps in §5 steps 5–6 and
> §15 are closed: ASSIGNED jobs and OFFERED jobs without a live offer are
> released, not refused. A due offer is expired, not rejected. The
> OFFERED + live-offer path described here is unchanged. See
> `docs/preassigned_release_state.md`.

Code: `app/schedule/actions.py` (`unassign_uncovered_preassigned`, new
`ScheduleImpactAction.UNASSIGN_WORKER`), `app/schedule/router.py` (the
Module 41 action route selects by `action`). No new model, table, column,
job/offer status, event type, actor type, state-machine edge or migration.

## 1. Why Module 42 exists

Module 41 lets operations reject a **dispatched** offer that the worker's
current schedule no longer covers. It refuses **pre-assigned** work: when
a pre-assigned offer is rejected, the job stays assigned and acceptable
(Module 22), and there was no way to release it. Module 42 adds one
explicit operations action that removes the invalid assignment and
returns the job to the existing dispatchable state.

## 2. Difference from Module 41

| | Module 41 `reject_offer` | Module 42 `unassign_worker` |
|---|---|---|
| Work type | dispatched (job unassigned) | pre-assigned (job names the worker) |
| Writes | offer → rejected; job reopened | offer → rejected; job reopened **and `assigned_worker_id` cleared** |
| Events | `offer_rejected`, `dispatch_reopened` | same two (the reopen carries extra metadata) |
| `result` | `offer_rejected` | `dispatch_reopened` |

The two paths are separate: each action refuses the other's work type.

## 3. Pre-assigned vs dispatched work

- **Pre-assigned:** `job.assigned_worker_id` names the worker, status
  ASSIGNED or OFFERED (`ALLOWED_FROM[ACCEPTED]`), with or without a
  Module 22 offer to the same worker (the seed has both: `job-1001`
  OFFERED + `offer-1001`, `job-1002` ASSIGNED + `offer-1002`).
- **Dispatched:** the job is unassigned and OFFERED, with the worker's live
  PENDING offer created by dispatch (Module 25).

## 4. Supported action

```
POST /api/v1/dev/operations/workers/{worker_id}/schedule-impact/actions
{"job_id": "job-123", "action": "unassign_worker"}
```

The same route, request model and response model as Module 41. Unknown
actions and extra fields return 422, so a client cannot send a replacement
worker or a schedule status.

Success (200):

```json
{
  "worker_id": "w-3003", "job_id": "job-123", "action": "unassign_worker",
  "result": "dispatch_reopened", "schedule_coverage": "scheduled_off",
  "job_status": "ready_for_dispatch", "job_assigned_worker_id": null,
  "offer": {"id": "offer-…", "status": "rejected", "rejection_reason": "scheduled_off", "...": "…"}
}
```

**Supported scope:** a pre-assigned job in **OFFERED** with the worker's
**live PENDING offer**. This is the only pre-assigned shape for which the
existing state machine has a path back to dispatch (§7). Everything else
is refused (§5).

## 5. Current-state validation

Checks run in order on fresh rows inside the request transaction. The
first failure is returned and nothing is written:

1. operations actor (401/403); worker exists (404);
2. job exists (404);
3. job unassigned and acceptable → 409
   `{"work_type": "dispatched", "current_status"}` (use `reject_offer`);
4. job not assigned to this worker, or past acceptance (accepted,
   en_route, arrived, …, completed, or already ready_for_dispatch) → 409
   `{"current_status"}`;
5. job ASSIGNED → 409 `{"work_type": "pre_assigned", "current_status": "assigned"}`.
   There is no existing transition back to dispatch (§15);
6. the worker's latest offer for the job is missing, closed or past
   `expires_at` → 409
   `{"work_type": "pre_assigned", "current_status": "offered", "offer_status": null|…}`.
   A due offer is reported as `expired` and **not** written;
7. schedule re-evaluated (§6).

Module 40 results, earlier responses and client data are never trusted.

## 6. Schedule validation

`app/offers/service.schedule_exclusion` (Module 37 `window_coverage`)
runs at action time. It is the same window and reasons as acceptance and
Module 40, and nothing is duplicated. Covered → 409
`{"schedule_coverage": "covered"}`, nothing written, and the worker can
still accept. Date exceptions apply (`day_off`, `working_override`).

## 7. Target job state: READY_FOR_DISPATCH

Proof from the existing architecture:

- `ALLOWED_FROM[READY_FOR_DISPATCH] = {OFFERED}`. The only way back to
  dispatch is Module 29's OFFERED → READY_FOR_DISPATCH, taken when the
  job's offer is rejected or expired.
- Dispatch (`offer_job`) requires READY_FOR_DISPATCH, unassigned, and no
  pending offer. The unique index `uq_job_offers_job_id_pending` also
  forbids a second live offer.
- So for an OFFERED pre-assigned job, READY_FOR_DISPATCH is valid **only
  once its pending offer is closed and the assignment is cleared**. That
  is exactly what the action does.
- From ASSIGNED, READY_FOR_DISPATCH is **not** reachable (neither in the
  backend map nor in the app's `JobStatusTransition`). Module 42 does not
  add that edge.

## 8. Atomicity

One request transaction (`get_db` commits on success and rolls back on any
error):

1. `record_rejection` (existing, shared with Module 41): guarded
   `UPDATE … WHERE status = 'pending'` → REJECTED with the schedule
   reason, plus `offer_rejected`. Its internal `reopen_for_dispatch` is a
   no-op because the job is still assigned.
2. `compare_and_set` (existing): `UPDATE jobs SET status =
   'ready_for_dispatch', assigned_worker_id = NULL WHERE id = ? AND status
   = 'offered' AND assigned_worker_id = <worker> AND no pending offer`,
   plus `dispatch_reopened`.

If either write matches nothing, the request gets a 409 and everything
rolls back. `assigned_worker_id = NULL` never exists without the
READY_FOR_DISPATCH status and its event, and the reverse is also true.

## 9. Audit behavior

Existing events only, once each:

1. `offer_rejected`: actor `system`, metadata
   `{"offer_id", "reason": <exclusion reason>, "requested_by": <operator>}`.
   This is identical to Module 41.
2. `dispatch_reopened` (`offered` → `ready_for_dispatch`): actor `system`,
   metadata `{"offer_id", "worker_id", "reason": "offer_rejected",
   "unassigned_worker_id", "requested_by"}`.

`dispatch_reopened` is defined as "OFFERED → READY_FOR_DISPATCH after
the job's offer was rejected or expired", which is exactly what happens.
The two extra metadata keys record that the reopen also removed the
assignment, and which operator asked for it. Metadata is free-form JSON,
so there is no constraint or migration. Two events are written rather than
one because the pending offer must be closed (the existing rejection) and
the status must change (the existing reopen), as in Module 41.

The worker's own event view (`GET /worker/jobs/{id}/events`) already
hides events of another worker's offer, so a later assignee sees a closed
OFFERED → READY_FOR_DISPATCH loop.

## 10. Actor semantics

The Module 25/41 convention applies: `actor_type = system`, operator in
`metadata.requested_by`. No operations actor type is added, because that
would change a CHECK constraint.

## 11. Concurrency

Everything is re-read per request. Between validation and the writes:

- worker accepts the offer / the job → the offer guard or the job CAS
  matches nothing → 409, full rollback;
- another operations request released it first → 409, full rollback;
- the assignment moved to another worker → job CAS (`assigned_worker_id
  = worker`) fails → 409;
- the job moved to a later state → job CAS (`status = offered`) fails.

Tests inject each of these after validation and confirm the action wrote
no rejection, unassignment or event. Schedule rows are not locked (same as
Modules 38–41). A schedule change after the read is not re-checked inside
the transaction.

## 12. No automatic dispatch

No offer is created, no candidate search or ranking runs. The job waits
in READY_FOR_DISPATCH for the existing explicit dispatch call
(`POST /dev/dispatch/jobs/{id}/offer`). There, the released worker is
excluded as `previously_offered` (Module 29), because their offer for this
job was rejected.

## 13. No automatic reassignment

No replacement worker is chosen. Availability, capacity, eligibility,
territory and the schedule are not touched.

## 14. No automatic multi-offer

Nothing is offered. At most one pending offer per job still applies.

## 15. Limitations / architectural gaps

- **ASSIGNED pre-assigned jobs are refused.** The state machine has no
  ASSIGNED → READY_FOR_DISPATCH (or any ASSIGNED →
  pre-acceptance) transition, and `dispatch_reopened` is defined only from
  OFFERED. Supporting them needs an approved state-machine edge (backend
  `ALLOWED_FROM`, and the app's `JobStatusTransition` mirror) and an
  agreed meaning for `dispatch_reopened` without a rejected offer. No
  migration would be needed.
- **OFFERED pre-assigned jobs without a live offer are refused** (the
  worker already rejected it, it expired, or none was created). There is
  no offer to reject, so there is no existing reopen reason.
- A pending offer to the same worker on an ASSIGNED job (seed
  `offer-1002`) is left as is. Closing it alone would not release the job.
- One job per request; no operator note; IST only, no overnight windows.

## 16. Future gap: replacement dispatch

Finding and offering a replacement remains the separate, explicit dispatch
workflow. Module 42 neither calls it nor changes it.

## Tests

`tests/test_preassigned_schedule_unassignment.py`.
