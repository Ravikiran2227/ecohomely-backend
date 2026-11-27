# Pending Offer Schedule Revalidation Foundation (Module 38)

**Module 38 does NOT automatically withdraw or cancel pending offers.**
It only refuses an acceptance while the worker's current schedule does not
cover the job.

Code: `app/offers/service.py` (`accept_offer` + `require_schedule_covers`,
made public in Module 39 so the direct pre-assigned acceptance shares it).
No new model, column, route, response schema, status, event type or
migration.

## 1. Why revalidation exists

Dispatch checks the schedule when it creates an offer (Modules 36/37). An
offer then stays PENDING until the worker answers or it expires, and
operations may change the worker's weekly schedule or date exceptions in
between. Without a second check, a worker could accept a job their
current schedule no longer covers.

## 2. Dispatch-time schedule validation (unchanged)

Preview, automatic offer and named-worker offer still exclude
`scheduled_off` / `schedule_insufficient` candidates exactly as in
Module 37. Module 38 does not touch `app/dispatch/`.

## 3. Acceptance-time schedule validation

`POST /api/v1/worker/offers/{offer_id}/accept` → `accept_offer`. The
existing guards run first, in their existing order, then the new check,
then the existing guarded writes — all in one transaction:

1. offer exists (404) and belongs to the authenticated worker (403);
   due offers are expired with the server clock (Module 29, lazy);
2. offer is PENDING (409 `offer_status`: expired / accepted / rejected);
3. the job is in a state that can become ACCEPTED (409 "no longer
   available");
4. **new — dispatched offers only (the job is unassigned):** the worker's
   current schedule must cover the job's expected window;
5. guarded compare-and-set of the job to ACCEPTED (+ the existing
   `accepted` event), then guarded PENDING → ACCEPTED of the offer.

The check runs in the same database transaction as the compare-and-set,
immediately before it; a refusal rolls the transaction back (the existing
pattern for a refused acceptance). The transaction architecture is not
redesigned.

**Update (Module 39 review fix): pre-assigned offers are now validated
too,** with the same `require_schedule_covers` call; see
`docs/preassigned_work_schedule_validation.md`. The original Module 38
scope was:

**Scope — dispatched offers only.** An offer whose job is still unassigned
was created by dispatch (Module 25/29) and was schedule-filtered then, so
it is revalidated. A pre-assigned offer (Module 22: the job already has
`assigned_worker_id`) was never schedule-filtered, and the same job can be
accepted directly through `/worker/jobs/{id}/accept`; it is not
revalidated and behaves exactly as before. This mirrors Module 29, which
also limits re-dispatch to dispatched jobs.

## 4. Current schedule as the source of truth

The check calls Module 37's `window_coverage(db, worker_id, start, end)`
with

```
start = job.scheduled_at
end   = job.scheduled_at + job.estimated_duration_minutes
```

reading the schedule rows as they are at acceptance. It does not use the
offer's creation time, a stored/cached result, the current time, or
availability. A refused offer can be accepted later if the schedule is
restored: the decision is re-made on every attempt.

## 5. `scheduled_off`

The worker is not scheduled at the job's start under the current
schedule. Response: `409 conflict`,
`details = {"exclusion_reasons": ["scheduled_off"]}` — the same error
shape dispatch already uses for a named-worker refusal.

## 6. `schedule_insufficient`

Scheduled at the start, but the current schedule does not continuously
cover the whole window. Same response shape with
`["schedule_insufficient"]`. No other reason or synonym exists.

## 7. Offer lifecycle behavior

A schedule refusal leaves the offer PENDING. A schedule change never:
cancels, rejects or expires the offer, reassigns the job, creates another
offer, or changes the job's status. The worker can still reject it
(Module 29 behaviour), and it still expires at `expires_at` by the
existing lazy rule — the expiry check runs before the schedule check, so
an expired offer answers "expired" as before. No offer status was added.

## 8. Job status behavior

On a schedule refusal: no status change, no assignment, no ACCEPTED
transition. The job stays OFFERED (unassigned) with its pending offer, so
dispatch still treats it as not dispatchable. On success the existing
transition is unchanged.

## 9. Audit/event behavior

No event type added. A refusal writes no event. A successful acceptance
writes exactly the existing `accepted` (worker) event after the existing
`offered` (system) event.

## 10. Date exception behavior

Through `window_coverage`, unchanged Module 35 semantics for the job's IST
start date: active `day_off` → `scheduled_off`; active `working_override`
→ only its blocks count (too short → `schedule_insufficient`, adjacent
blocks join); otherwise the weekly schedule. Removing an exception
restores the weekly answer.

## 11. Cross-day limitation

Module 37's result is reused as is: a window ending on a later IST date
is never covered (`schedule_insufficient` if scheduled at the start,
`scheduled_off` otherwise). No overnight scheduling.

## 12. Why no schedule snapshot is stored

The rule is "the schedule now must cover the job", not "the schedule has
not changed since the offer". A snapshot, version or hash would refuse
harmless changes (e.g. a block added elsewhere in the week) and would add
a second source of truth. The live evaluation is cheap (one read of the
start date's blocks) and authoritative.

## 13. Known limitations

- (Closed by Module 39: pre-assigned offers and the direct
  `/worker/jobs/{id}/accept` path are now schedule-checked.)
- The worker is not told in advance that their schedule no longer covers a
  pending offer; they learn it when accepting (no notifications).
- Operations get no signal that a pending offer has become unacceptable;
  it simply expires or is rejected through the existing lifecycle.
- The check and the compare-and-set share a transaction but schedule rows
  are not locked; a schedule edit committed in the instant between them
  is not seen (the same isolation as every other read guard).
- IST only; no overnight windows (Module 37).
- A job's `scheduled_at`/duration changing after the offer is honoured
  (the current values are used), but no flow changes them today.

## 14. Future considerations (not implemented)

- Showing a pending offer's schedule fit in the worker app or ops tools.
- Operations-initiated withdrawal of an offer that no longer fits.
- Deciding whether pre-assigned work should also respect schedules.
- Row locking / serializable isolation if concurrent schedule edits
  become a real risk.

## Tests

`tests/test_pending_offer_schedule_revalidation.py` (19): unchanged
schedule accepts (exact events); insufficient → `schedule_insufficient`;
not scheduled at start (later block, short block, no schedule) →
`scheduled_off`; refusal writes nothing (offer pending, job offered and
unassigned, no event); restoring the schedule accepts the same offer; a
schedule change withdraws nothing and dispatch still sees the live offer;
the worker can still reject; working override; day off and its removal;
expiry answered first and unchanged; ownership (403/404) before schedule;
another worker's offer refused even when that worker is scheduled; an
already accepted offer keeps its answer; job state checked first;
pre-assigned offers not revalidated; cross-day follows Module 37;
offer creation still filters.
