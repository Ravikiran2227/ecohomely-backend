# Pre-Assigned Work Release & Re-Dispatch State (Module 43)

**A released pre-assigned job is unassigned and back in
READY_FOR_DISPATCH, offered to nobody. Module 43 does not choose,
offer or assign a replacement worker.**

Code: `app/jobs/release.py` (`release_preassigned_assignment`, the one
release operation), `app/schedule/actions.py` (`unassign_worker` now
calls it), `app/jobs/transitions.py` (one backend-only edge),
`app/jobs/router.py` (worker event-history filter), `app/schedule/router.py`
(`offer` may be null). No new job/offer status, event type, actor type,
table, column or migration. No Flutter change.

## 1. Why Module 43 exists

Module 42 could release only an OFFERED pre-assigned job that had the
worker's live pending offer. Two gaps remained, both refused with a 409:

1. ASSIGNED pre-assigned jobs (with or without an offer);
2. OFFERED pre-assigned jobs with no live offer.

Module 43 defines one release operation for all pre-assigned work still
awaiting acceptance, and routes Module 42's action through it.

## 2. Current pre-assigned states (from code)

| Status | Meaning in code |
|---|---|
| `ready_for_dispatch` | Unassigned. No pending offer. The only status dispatch (`offer_job`) accepts (Module 25). Reached by Module 29's reopen and now by a release. Territory is editable. |
| `offered` | Either **dispatched** (unassigned, one pending offer from dispatch) or **pre-assigned** (assigned, usually with a Module 22 offer to the same worker; the offer may since be rejected or expired, and the job then stays `offered` and assigned). Acceptable. |
| `assigned` | Pre-assigned, waiting for acceptance. May also carry a Module 22 pending offer to the same worker (seed `job-1002` + `offer-1002`). Acceptable. |

Pre-assigned = `assigned_worker_id` set and status in
`ALLOWED_FROM[ACCEPTED]` = {`assigned`, `offered`}. Both acceptance routes
(direct and offer) accept it, after the Module 39 schedule check.

## 3. Release semantics

Release means four things:

- `assigned_worker_id` is cleared;
- the job moves to READY_FOR_DISPATCH, the existing dispatchable state;
- any pending offer of the worker's is closed through the existing paths;
- no replacement is chosen, no offer is created, dispatch is not called.

## 4. Allowed transitions

| From | To | How |
|---|---|---|
| `offered` (pre-assigned) | `ready_for_dispatch` | existing edge (Module 29) |
| `assigned` (pre-assigned) | `ready_for_dispatch` | **new backend-only edge** |

`ALLOWED_FROM[READY_FOR_DISPATCH] = {OFFERED, ASSIGNED}`.

The ASSIGNED edge is valid for four reasons:

- ASSIGNED and OFFERED are already treated as one stage, "awaiting
  acceptance": both lead to ACCEPTED with the same `accepted` event.
- A pre-assigned OFFERED job may have no live offer, which makes it the
  same situation as an ASSIGNED one.
- Returning either to READY_FOR_DISPATCH skips no lifecycle step, because
  nothing has been accepted.
- No later status can be released. The release requires the status to be
  in `ALLOWED_FROM[ACCEPTED]`, so `accepted`, `en_route`, `arrived`,
  `scope_confirmed`, `in_progress`, `checklist_completed`,
  `evidence_submitted`, `customer_confirmation`, `quality_review`,
  `re_clean_required`, `quality_passed` and `completed` are refused.
  `requested`, `validated` and `ready_for_dispatch` are refused as well.

The edge is used only by `app/jobs/release.py`. `compare_and_set` does not
consult the map, so the map entry documents the state machine and no route
gains it. No worker route targets READY_FOR_DISPATCH.

## 5. Offer handling

Only the job's pending offer (at most one, by unique index) is acted on:

| Situation | Behaviour |
|---|---|
| worker's **live** pending offer (ASSIGNED or OFFERED) | existing `record_rejection`: offer → `rejected`, reason = schedule exclusion, `offer_rejected` event. Unchanged Module 42 behaviour. |
| worker's pending offer **past `expires_at`** | existing lazy expiry (`expire_due_offers_for_job`): offer → `expired`, `response_at = now`, no event of its own. It is **not** rejected. |
| **no** offer, or worker's offer already rejected / expired / cancelled | nothing to close; offers untouched. |
| another worker's pending offer on the job | 409, nothing written. Not reachable through the lifecycle, because dispatch needs an unassigned job. |
| an **accepted** offer on a still-pending job | 409 `offer_status: accepted`. Not reachable through the lifecycle. |

No offer is fabricated, deleted, cancelled or falsely rejected. There is
no `offer_rejected` event unless a real pending offer was rejected.

## 6. Event semantics

**Decision: reuse `dispatch_reopened`. No new event type.**

- The event taxonomy is keyed by target status. `EVENT_TYPE_BY_TARGET`
  gives each reachable status one event, and `compare_and_set` records it
  automatically. `dispatch_reopened` is the event for reaching
  READY_FOR_DISPATCH, and the job is open for dispatch again.
- There is precedent for several from-statuses sharing one event:
  `accepted` covers both OFFERED → ACCEPTED and ASSIGNED → ACCEPTED, and
  `from_status` tells them apart.
- An `assignment_released` type would be a second event for the same
  target. It would break the one-target-one-event invariant and need a
  special case in `compare_and_set`. It would also change the
  `ck_job_events_type_valid` CHECK constraint, which needs a migration
  (as 0008 did for `dispatch_reopened`).
- `offer_rejected` is used only when an offer really was rejected.

Event written by every release:

| Field | Value |
|---|---|
| `event_type` | `dispatch_reopened` |
| `from_status` | `assigned` or `offered` |
| `to_status` | `ready_for_dispatch` |
| `actor_type` / `actor_id` | `system` / null |
| metadata | `offer_id` (only when the release closed an offer), `worker_id`, `reason`, `unassigned_worker_id`, `requested_by` |

`reason` is `offer_rejected` when a live offer was rejected (Module 42,
unchanged), otherwise `assignment_released`. `unassigned_worker_id` is
present only on releases, which separates them from Module 29 reopens
(those carry no such key).

Release events and their counts:

| Situation | Events |
|---|---|
| live offer | `offer_rejected` + `dispatch_reopened` |
| due offer / no offer / closed offer | `dispatch_reopened` only |

`dispatch_reopened`'s comment in `app/jobs/events.py` now describes both
uses.

Worker visibility: `GET /worker/jobs/{id}/events` already hid another
worker's offer events. It now also hides an event whose
`unassigned_worker_id` is another worker. A later assignee sees the chain
start at `ready_for_dispatch → offered`, as for any dispatched job, and
never sees the released worker's id.

## 7. Actor semantics

Same as Modules 25/41/42: `actor_type = system`, operator in
`metadata.requested_by`. No new actor type and no migration.

## 8. Schedule validation

The release operation does not decide *why* a release is allowed. The
caller passes a `cause(job)` hook, which is the same idiom as
`transition_job`'s `validate`. `unassign_worker` is the only caller. Its
hook calls `schedule_exclusion` (on Module 37's `window_coverage`) after
the state checks. If the job is covered, the result is a 409
`{"schedule_coverage": "covered"}` and nothing is written. Schedule logic
is not duplicated, and there is no generic release endpoint or force-state
API.

## 9. Concurrency and current-state validation

Each request re-reads the rows. It never trusts a Module 40 report. Checks
run in this order, and the first failure is returned with nothing written:

1. operations actor (401/403); worker exists (404); job exists (404);
2. unassigned and acceptable → 409 `work_type: dispatched`;
3. not assigned to this worker, or not awaiting acceptance → 409 `current_status`;
4. another worker's pending offer / an accepted offer → 409;
5. schedule cause → 409 `covered`.

Writes, in one request transaction (`get_db` rolls back on any error):

1. close the worker's pending offer: guarded `UPDATE … WHERE status = 'pending'`
   (rejection, or the existing expiry);
2. `compare_and_set`: `status = <validated status> AND assigned_worker_id =
   <worker> AND no pending offer` → `ready_for_dispatch`, `assigned_worker_id
   = NULL`, plus the event.

Tests commit each of these races after validation and before the writes.
Every one results in a 409 with no event and no partial write:

- direct acceptance;
- offer acceptance (live and due);
- another release first;
- reassignment;
- the job advancing;
- a new pending offer appearing.

Schedule rows are not locked (same as Modules 38–42). A schedule change
committed after the read is not detected inside the transaction.

## 10. Target READY_FOR_DISPATCH semantics

After a release the job matches what dispatch already requires:
READY_FOR_DISPATCH, unassigned, no pending offer. It looks exactly like a
Module 29 reopened job.

The existing `offer_job` consumes it. The released worker is excluded:

- as `previously_offered` when their offer was rejected or expired;
- in any case as `scheduled_off` / `schedule_insufficient` while the
  schedule conflict lasts.

## 11. Why no automatic dispatch occurs

A release is an assignment decision; dispatch is a separate, explicit,
one-offer call (Module 25). Combining them would create offers without an
operator choosing to. No `offer_job` call, candidate search, ranking,
notification or background work happens.

## 12. Why no automatic reassignment occurs

Choosing a replacement involves eligibility, availability, capacity,
territory, schedule and ranking, and dispatch already owns that decision.
The release selects no worker and changes none of those inputs.

## 13. Module 42 integration

`unassign_worker` → `unassign_uncovered_preassigned` (schedule hook) →
`release_preassigned_assignment`. There is one implementation.

- OFFERED + live offer: identical events, metadata, response and refusals
  to Module 42.
- ASSIGNED, and OFFERED without a live offer (none, closed or due): Module 42
  refused these, and they are now released. The three Module 42 tests that
  asserted those refusals were retired, with a pointer to
  `tests/test_preassigned_release_state.py`.
- `reject_offer` (Module 41) is unchanged, and it still refuses
  pre-assigned work with the same details and message.
- The response's `offer` is null when the release closed no offer.

## 14. Flutter state mirror

**No change.** The app's `_validNextStatuses` lists only moves the app
performs. It already leaves out the backend-only dispatch
(READY_FOR_DISPATCH → OFFERED) and Module 29 reopen (OFFERED →
READY_FOR_DISPATCH), so ASSIGNED → READY_FOR_DISPATCH belongs outside it
too. The app maps job events by `from_status`/`to_status` (`jobEventFromApi`),
not by event type, so the reused event needs nothing.

`test_backend_and_flutter_transition_maps_agree` checks that the app's map
equals the backend map minus the backend-only targets. The test is skipped
when the app is not checked out next to the backend.

## 15. Limitations

- A schedule conflict is the only supported cause. Releasing for any other
  reason has no entry point.
- One job per request; no operator note; IST only, no overnight windows.
- Schedule rows are not locked.
- A pre-assigned job never released stays assigned. Nothing releases it
  automatically.

## 16. Future dispatch/reassignment work

- Choosing and offering a replacement stays with the explicit dispatch
  workflow, which Module 43 does not change.
- Any other release cause (for example, a worker deactivated) would
  supply its own `cause` hook to the same operation, not a new release
  path.

## Tests

`tests/test_preassigned_release_state.py` (Module 43);
`tests/test_preassigned_schedule_unassignment.py` (Module 42 path).
