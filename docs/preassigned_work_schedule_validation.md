# Pre-Assigned Work Schedule Validation (Module 39)

**Module 39 validates schedule only at pre-assigned job acceptance.
It does not monitor or invalidate already accepted work.**

Code: `app/jobs/router.py` (`accept_job` passes a `validate` hook) and
`app/offers/service.py` (`require_schedule_covers`, made public;
`accept_offer` calls it for every offer — review fix). No new
model, column, route, response schema, job/offer status, event type or
migration.

## 1. Why Module 39 exists

Module 38 re-checked the schedule when a worker accepts a **dispatched**
offer. A **pre-assigned** job (the job already names the worker) could
still be accepted directly regardless of the worker's schedule. Module 39
applies the same acceptance-time rule to that direct path.

## 2. Direct/pre-assigned acceptance path

`POST /api/v1/worker/jobs/{job_id}/accept` → `accept_job` →
`transition_job` (unchanged), in order:

1. authenticated worker (401);
2. job exists (404) and is assigned to this worker (403 — the existing
   `load_owned_job` rule);
3. the job's status may move to ACCEPTED (from ASSIGNED or OFFERED; 409
   with `current_status` / `requested_status` otherwise);
4. **new:** the `validate` hook calls `require_schedule_covers` — the
   worker's current schedule must cover the job's expected window;
5. the existing guarded compare-and-set (`worker_id` + expected status)
   to ACCEPTED, which appends the existing `accepted` event.

Only pre-assigned jobs can use this route: a dispatched job is unassigned
until its offer is accepted, so step 2 refuses it (403).

## 3. Offer acceptance path (dispatched and pre-assigned offers)

`POST /api/v1/worker/offers/{offer_id}/accept` calls the same
`require_schedule_covers` after its ownership/expiry/pending/job-state
guards, for **every** offer:

- a dispatched offer (job unassigned) — Module 38, unchanged;
- a pre-assigned offer (Module 22: the job already names the worker) —
  added by the Module 39 review fix. Before it, such an offer (e.g. seeded
  `offer-1001`) could accept the pre-assigned job without a schedule
  check, bypassing the direct route's rule.

Every route that can accept pre-assigned work now respects the worker's
current schedule. A refused pre-assigned offer stays PENDING, its job
stays OFFERED and assigned, and no event is written.

## 4. Shared schedule validation rule

One function, `app/offers/service.require_schedule_covers(db, job,
worker_id)`, is used by both paths. It is the only place that:

- computes the window: `job.scheduled_at` to
  `job.scheduled_at + job.estimated_duration_minutes`;
- evaluates it, with Module 37's `window_coverage` (one read of the start
  date's blocks — the single schedule engine);
- chooses the reason and raises the 409.

It writes nothing. The only change needed for sharing was renaming it
from `_require_schedule_covers` to public; it imports `ExclusionReason`
inside the function, as before, because `app/dispatch/service.py` imports
the offers service. No package was restructured.

It uses the schedule as stored at the moment of acceptance — never the
job's or an offer's creation time, the current time, a cached result or
availability.

## 5. `scheduled_off`

Not scheduled at the job's start under the current schedule:
`409 conflict`, `details = {"exclusion_reasons": ["scheduled_off"]}`.

## 6. `schedule_insufficient`

Scheduled at the start but the whole window is not continuously covered:
same shape with `["schedule_insufficient"]`. The two never appear
together; no other reason exists.

| Schedule | Job | Result |
|---|---|---|
| 09:00–17:00 | 10:00–12:00 | accepted |
| 09:00–17:00 | 16:00–18:00 | `schedule_insufficient` |
| 09:00–17:00 | 18:00–20:00 | `scheduled_off` |
| weekly 09:00–17:00 + override 10:00–12:00 | 10:00–12:00 | accepted |
| `day_off` | any | `scheduled_off` |

## 7. Date exceptions

Through `window_coverage`, Module 35 semantics for the job's IST start
date: `day_off` → no blocks; `working_override` → only its blocks;
otherwise the weekly schedule. No exception type added.

## 8. Cross-day limitation

Module 37's result is reused: a window ending on a later IST date
(including exactly midnight) is not covered. No overnight blocks,
cross-day joining or timezone rule was added.

## 9. Authorization behavior

The existing 401/404/403 checks run before the schedule is read. A worker
accepting another worker's job gets the existing 403 — even if they are
perfectly scheduled — and the response carries no schedule information.

## 10. Transaction behavior

The schedule check runs inside the request's single transaction, after
the reads and immediately before the guarded compare-and-set; nothing is
committed in between. The request session rolls back on any error, so a
refusal writes nothing. Isolation is unchanged: schedule rows are not
locked (as in Module 38).

## 11. Failed acceptance behavior

409 with the reason. No status change, no (re)assignment, no event, no
offer created, nothing cancelled, rejected or reassigned. The job stays
ASSIGNED (or OFFERED) and the worker can try again; once operations
restore a covering schedule, the same job is accepted normally.

## 12. Successful acceptance behavior

Exactly as before: ASSIGNED/OFFERED → ACCEPTED, same assignee, one
existing `accepted` event (actor: the worker, same from/to statuses).

## 13. No retroactive invalidation

Once accepted, a schedule change does nothing to the job: no status
change, cancellation, unassignment, reassignment, incident, event or
notification. Later lifecycle steps (start journey, …) are not
schedule-checked. There is no post-acceptance monitoring.

## 14. Known limitations

- The dev seed gives `w-1001`/`w-2002` no schedule, so in a freshly seeded
  dev backend they can no longer accept their pre-assigned jobs (direct
  route or seeded offers `offer-1001`/`1002`/`1003`) until operations set
  a schedule. The seed was not
  changed (Module 34/35 tests require seeded workers to start unscheduled).
- No advance warning to the worker or operations that an assigned job no
  longer fits the schedule.
- IST only; no overnight windows; schedule rows not locked.

## 15. Future considerations (not implemented)

- Showing schedule fit on assigned jobs in the worker app / ops tools.
- An operations view of accepted work that no longer fits the schedule.
- Dev seed schedules, together with the Module 34/35 test assumptions.

## Tests

`tests/test_preassigned_job_schedule_validation.py` (direct route and,
since the review fix, pre-assigned offers). Existing
Module 22–24 suites (`test_offers`, `test_job_actions`, `test_job_events`)
accept seeded pre-assigned jobs; they now opt into the
`scheduled_seed_workers` fixture (`tests/conftest.py`), which gives the
seeded workers a 00:00–23:59 schedule every day. Their assertions are
unchanged. The shared `schedule_every_day` helper was widened from
06:00–22:00 to 00:00–23:59 because seeded `job-1002` runs 21:00–22:30 IST.
