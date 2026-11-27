# Schedule Impact Operations Actions (Module 41)

**Module 41 does not automatically resolve schedule conflicts.
Operations must explicitly invoke a supported action.**

Code: `app/schedule/actions.py` (`reject_uncovered_offer`),
`app/schedule/router.py` (`POST .../schedule-impact/actions`),
`app/offers/service.py` (`record_rejection`, extracted from
`reject_offer`). No new model, table, column, job/offer status, event
type, actor type or migration.

## 1. Why Module 41 exists

Module 40 reports pending work that a worker's current schedule no longer
covers, and deliberately changes nothing. Module 41 adds the first
explicit, operations-only decision on that information: one command, one
job, executed through an existing authoritative write.

## 2. Relationship to Module 40

Separate concepts, separate routes:

- `GET /dev/operations/workers/{id}/schedule-impact` — unchanged, read
  only.
- `POST /dev/operations/workers/{id}/schedule-impact/actions` — the
  command.

The action never reads a stored or earlier report (none exists). It
re-derives everything from current rows, using the same
`schedule_exclusion` rule that Module 40 and acceptance use.

## 3. Explicit action principle

Nothing happens because a report says `scheduled_off` or
`schedule_insufficient`. An uncovered offer stays PENDING, and an
uncovered pre-assigned job stays assigned, until operations call the
action. There is no watcher, scheduler, hook or notification.

## 4. Supported action

Existing workflows found while inspecting the code:

| Candidate | Existing workflow? | Usable here |
|---|---|---|
| A. Reject a pending offer | Yes, as a **worker** action (`reject_offer`): guarded PENDING→REJECTED, `offer_rejected` event, reopen a dispatched job | **Yes**: same write, new operations entry point |
| B. Expire a pending offer | Only lazy, time-based (`expires_at <= now`); no "expire now" | No |
| C. Reopen / redispatch | Reopen happens only inside reject/expire. Dispatch (`/dev/dispatch/jobs/{id}/offer`) needs READY_FOR_DISPATCH | Reopen comes with A; redispatch stays a separate explicit call |
| D. Unassign a worker | None | No |
| E. Change job territory | Yes (`PUT /dev/operations/jobs/{id}/territory`), but refused once the job is offered or assigned | No: never applies to pending work |

`reject_offer` request:

```json
{"job_id": "job-123", "action": "reject_offer"}
```

The offer is found from job + worker (at most one pending offer per job
exists), so no `offer_id` is needed. Unknown actions and extra fields
return 422.

Success response (200):

```json
{
  "worker_id": "w-3003", "job_id": "job-123", "action": "reject_offer",
  "result": "offer_rejected", "schedule_coverage": "scheduled_off",
  "job_status": "ready_for_dispatch", "job_assigned_worker_id": null,
  "offer": {"id": "offer-…", "status": "rejected", "rejection_reason": "scheduled_off", "...": "…"}
}
```

`offer` is the existing `OfferResponse`. `result` names the existing
event the action recorded.

Effect is exactly the existing rejection: offer → `rejected` with
`response_at = now` and `rejection_reason` = the current exclusion reason;
job `offered` → `ready_for_dispatch` (existing `reopen_for_dispatch`).
The job is offered to nobody.

## 5. Pre-assigned vs dispatched work

- **Dispatched** (job unassigned, OFFERED, worker's live pending offer):
  `reject_offer` is supported.
- **Pre-assigned** (job assigned to the worker, ASSIGNED/OFFERED, with or
  without its Module 22 offer): **refused**, 409 with
  `{"work_type": "pre_assigned", "current_status": …}`. The existing
  rejection deliberately leaves a pre-assigned job assigned (no reopen),
  and the direct accept route would still accept it, so rejecting its
  offer would resolve nothing. Releasing it needs an unassign workflow,
  which does not exist (§15).

## 6. Current-state revalidation

The checks run in this order on fresh rows, inside the request
transaction. The first that fails is returned:

1. operations actor (401/403); worker exists (404);
2. job exists (404);
3. job assigned to this worker and acceptable → 409 pre-assigned;
   assigned to anyone otherwise (including this worker after acceptance,
   or a later status) → 409 `current_status`;
4. the worker's latest offer for the job exists (404 `Offer not found.`);
5. offer is PENDING (409 `offer_status`: accepted/rejected/expired/cancelled);
6. offer is not past `expires_at` (409 `offer_status: expired`);
7. job is OFFERED (409 `current_status`);
8. schedule re-evaluated (§7).

## 7. Schedule revalidation

`app/offers/service.schedule_exclusion` (Module 37 `window_coverage`,
same window and reasons as acceptance and Module 40) is evaluated at
action time. If the work is now covered: 409
`{"schedule_coverage": "covered"}`, nothing written, and the worker can
still accept. Date exceptions apply as everywhere (day_off, working_override).

## 8. Authorization

Existing `OperationsActor` (`dev-operations:<id>`) on the existing
schedule `dev_router`, mounted only with dev auth. Worker tokens
(including the affected worker) → 403; customer and quality reviewer →
403; no or invalid token → 401.

## 9. Audit behavior

Reuses the existing events, written once each in the same transaction:

1. `offer_rejected` — actor `system`, metadata
   `{"offer_id", "reason": <exclusion reason>, "requested_by": <operator id>}`;
2. `dispatch_reopened` (`offered` → `ready_for_dispatch`) — actor
   `system`, the existing `reopen_for_dispatch` metadata.

The actor model has no operations actor type (`worker`, `customer`,
`quality_reviewer`, `system`). Adding one would change a DB CHECK
constraint, which means a migration. Module 41 follows the existing
dispatch precedent (Module 25: `system` + `requested_by`). The worker's own
rejection is unchanged (actor `worker`, metadata `{offer_id, reason}`).
No action history table.

## 10. Concurrency / stale state

- Everything is re-read per request; a Module 40 result is never trusted.
- The offer write is the existing guarded
  `UPDATE … WHERE status = 'pending'`. A concurrent accept, reject or
  expiry makes it match nothing → 409, and the request rolls back with no event.
- The reopen is the existing guarded compare-and-set
  (`offered`, unassigned, no other pending offer).
- A refused action writes nothing, **including the lazy expiry** the
  worker paths apply. A due offer is refused as expired and left for the
  existing paths to expire.
- Schedule rows are not locked (same as Modules 38/39).

## 11. No automatic reassignment

After the action the job is READY_FOR_DISPATCH and unoffered. Offering it
again is the existing explicit dispatch call. That call excludes the
rejected worker for this job (`previously_offered`, Module 29).

## 12. No automatic cancellation

No job is cancelled (no such status exists), unassigned or expired. A
schedule change alone, or reading the report, changes nothing.

## 13. No automatic multi-offer

The action creates no offer. Only one pending offer per job can exist
(existing unique index).

## 14. Known limitations

- One supported action, dispatched offers only.
- The operator appears only in event metadata (`requested_by`), not as a
  typed actor.
- The rejection reason is the schedule reason; no free-text operator note.
- One job per request; no bulk action.
- IST only, no overnight windows (Module 37).

## 15. Unsupported actions and why they were not invented

- **Unassign / release pre-assigned work:** no workflow, transition or
  event exists. It would need a new assignment rule and audit semantics.
- **Force-expire an offer:** expiry is defined by `expires_at` only.
  "Expire now" would be a second expiry mechanism, and the rejection
  already covers the operational need for dispatched offers.
- **Cancel a job:** no cancelled job status exists.
- **Reassign / auto-redispatch:** explicitly out of scope; dispatch
  remains a separate explicit call.
- **Change territory:** exists, but is refused for offered or assigned
  jobs and is unrelated to the schedule.

## Tests

`tests/test_schedule_impact_actions.py`.
