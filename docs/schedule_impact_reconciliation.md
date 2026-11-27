# Pending Work Schedule Impact & Reconciliation (Module 40)

**Module 40 reports schedule impact on pending work. It does not mutate
jobs, offers, assignments, schedules, or audit history.**

Code: `app/schedule/impact.py` (`pending_work_impact`),
`app/schedule/router.py` (`GET .../schedule-impact`),
`app/offers/service.py` (`schedule_exclusion`, extracted from
`require_schedule_covers`). No new model, column, table, job/offer status,
event type or migration.

## 1. Why Module 40 exists

Modules 36–39 check the schedule at dispatch and at acceptance. Between
the two, operations can change a worker's schedule (weekly blocks or a
date exception) while the worker still has work waiting for acceptance.
Nothing reported that. Module 40 lets operations ask, explicitly:
*which of this worker's pending work does their current schedule no
longer cover?*

## 2. Definition of pending work

Work the worker can still accept — exactly what the two existing
acceptance paths would consider. The acceptable job statuses are taken
from the lifecycle itself, `ALLOWED_FROM[ACCEPTED]` = `assigned`,
`offered`.

| Kind | Condition | Acceptance path |
|---|---|---|
| `pre_assigned` | `jobs.assigned_worker_id = worker` and status `assigned`/`offered` | `POST /worker/jobs/{id}/accept` (and the job's pre-assigned offer, if any) |
| `dispatched` | the worker's `pending` offer with `expires_at > now`, whose job is unassigned and `offered`/`assigned` | `POST /worker/offers/{id}/accept` |

Excluded: `requested`, `validated`, `ready_for_dispatch` (not yet the
worker's to accept); `accepted` and every later status (`en_route` …
`completed`, `re_clean_required`, `quality_passed`); offers that are
`accepted`, `rejected`, `expired`, `cancelled`, or still stored `pending`
but past `expires_at`; a pending offer whose job is no longer acceptable
or is assigned to a different worker (`accept_offer` would refuse it).
There is no job "cancelled" status in the lifecycle.

## 3. Pre-assigned job evaluation

Every job assigned to the worker in `assigned`/`offered` is evaluated,
whether or not it has a live offer. If it does (Module 22 pre-assigned
offer), that offer's id and expiry are attached to the same item.

## 4. Pending offer evaluation

A live pending offer on an unassigned job is one `dispatched` item; the
job (not the offer) supplies the window. Pre-assigned and dispatched items
go through the same function — there is one rule for both.

## 5. Coverage states

`schedule_coverage` is one of:

- `covered` — the current schedule covers the whole window;
- `scheduled_off` — not scheduled at the job's start;
- `schedule_insufficient` — scheduled at the start, window not
  continuously covered.

`exclusion_reasons` is `[]` when covered, otherwise the one reason (the
dispatch/acceptance shape).

## 6. Existing exclusion reasons

Only `ExclusionReason.SCHEDULED_OFF` / `SCHEDULE_INSUFFICIENT` (Modules
36/37). No new reason. Selection is done by
`app/offers/service.schedule_exclusion`, which `require_schedule_covers`
(acceptance) now also calls — so the report and acceptance cannot
disagree. Window: `scheduled_at` to `scheduled_at +
estimated_duration_minutes`, end exclusive, no buffers, evaluated by
Module 37's `window_coverage`.

## 7. Current schedule authority

Each request reads the schedule as stored at that moment. No offer-time
or dispatch-time snapshot, cache, version or stored result exists.
`evaluated_at` in the response is the server clock at evaluation —
informational, never persisted. Timezone: IST (UTC+05:30) via the
existing schedule service; unchanged.

## 8. Date exceptions

Through `window_coverage`, Module 35 semantics for the job's IST start
date: `day_off` → nothing covered (`scheduled_off`); `working_override` →
only its blocks; otherwise the weekly blocks.

## 9. Read-only guarantee

The endpoint issues SELECTs only. It does not update jobs, offers or
assignments; does not reject, expire, cancel, reassign or create
anything; writes no job event; and does not touch schedules,
availability, capacity, eligibility or territory.

**Expiry:** the existing offer reads (`list_offers`, `load_owned_offer`)
and dispatch apply lazy expiry — a write (`pending → expired`, plus a
`dispatch_reopened` reopen for dispatched jobs). Module 40 does **not**
call it. It filters `expires_at > now` instead (the same boundary as
`_expire`'s `expires_at <= now`), so a due offer is simply left out and
stays stored `pending` until one of the existing paths expires it. A
pre-assigned job whose offer is due remains pending work (the direct
accept route still accepts it) and is reported without `offer_id`.

## 10. Operations access

`GET /api/v1/dev/operations/workers/{worker_id}/schedule-impact`, on the
existing schedule `dev_router`: mounted only with dev auth, guarded by
`OperationsActor` (`dev-operations:<id>`). Worker tokens (including the
worker themselves) → 403; customer/quality tokens → 403; no token → 401;
unknown worker → 404 `not_found`.

Response:

```json
{
  "worker_id": "w-3003",
  "workforce_type": "employee",
  "worker_active": true,
  "evaluated_at": "2030-01-01T12:00:00+00:00",
  "summary": {"total_pending": 2, "covered": 1, "scheduled_off": 0, "schedule_insufficient": 1},
  "items": [
    {
      "work_type": "dispatched",
      "job_id": "job-d",
      "job_status": "offered",
      "offer_id": "offer-123",
      "offer_expires_at": "2030-01-02T12:00:00+00:00",
      "scheduled_at": "2030-01-07T10:30:00+00:00",
      "estimated_duration_minutes": 120,
      "schedule_coverage": "schedule_insufficient",
      "exclusion_reasons": ["schedule_insufficient"]
    }
  ]
}
```

Items are ordered by `scheduled_at`, then job id. No new envelope: the
same plain-model style as the other operations schedule responses.

## 11. No automatic reassignment

No candidate search, ranking, second worker, new offer or reassignment
status. Choosing what to do with uncovered work is an operations decision
outside this module.

## 12. No automatic offer cancellation/rejection

An uncovered offer is reported, nothing more. It stays `pending`; the
worker can still reject it; accepting it is refused by Modules 38/39
while uncovered and allowed once the schedule covers it again.

## 13. No retroactive invalidation of accepted jobs

Accepted (and later) work is not part of the report and is never
re-checked; schedule changes have no effect on it.

## 14. Known limitations

- On demand only: no push, notification, watcher or history of impacts.
- One worker per request; no cross-worker / territory-wide view.
- The report is a point-in-time read. A `covered` result is not an
  approval; acceptance re-checks the schedule as it is then.
- Schedule evaluation is per item (a few reads per item via
  `window_coverage`); fine for a worker's handful of pending items, not
  intended for bulk scans.
- Due-but-unexpired-in-storage offers are hidden rather than shown as
  expired, by design (no write).
- IST only; no overnight windows (Module 37 cross-day rule applies).
- Dev seed workers have no schedule, so seeded pending work reports
  `scheduled_off` until operations set one.

## 15. Future considerations (not implemented)

- An operations action per item (withdraw, re-dispatch), each an explicit
  audited decision.
- A multi-worker or territory view of uncovered pending work.
- Exposing schedule fit to the worker app.
- Batching schedule reads per date if worker queues grow.

## Tests

`tests/test_schedule_impact_reconciliation.py`.
