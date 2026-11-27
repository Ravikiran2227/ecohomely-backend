# Workforce Work Schedule Foundation (Module 34)

## Purpose

A backend-authoritative record of **when a worker is planned to work**,
for employees and vendor workers alike (one model, one set of rules).

Code: `app/schedule/` (`models.py`, `service.py`, `router.py`), migration
`0010_worker_schedules`.

**Schedule does not automatically control availability.**
**Module 34 does not use schedule in dispatch.**

## Separate concepts

| Concept | Question | Owner |
|---|---|---|
| Schedule (this module) | When is this worker planned to work? | operations |
| Availability (Module 26) | Is this worker operationally available right now? | the worker |
| Capacity (Module 26) | How much workload can this worker take? | operations (max) / derived (workload) |
| Eligibility (Module 27) | Is this worker qualified for this service? | operations |
| Territory (Module 30) | Which territories does this worker serve? | operations |

They are never merged. A schedule does not change availability, capacity,
eligibility or territory coverage, and none of them reads the schedule.

- Scheduled + availability `unavailable` = scheduled, but currently unavailable.
- Scheduled + availability `available` = scheduled and currently available.
- Not scheduled + availability `available` = availability is still whatever
  the worker set; nothing changes it.

Workers are **not** made available at a block's start or unavailable at
its end.

## Data model

`worker_schedule_entries` — one row per worker + day + time block:

| Column | Notes |
|---|---|
| `id` | `sched-<hex>` |
| `worker_id` | FK → `workers.id` (ON DELETE CASCADE, like skills) |
| `day_of_week` | integer, `0` = Monday … `6` = Sunday (Python `weekday()`); CHECK 0–6 |
| `start_time`, `end_time` | local wall-clock times, minute precision; CHECK `start_time < end_time` |
| `active` | false = no longer part of the plan |
| `created_at`, `updated_at` | server clock |

Unique (`worker_id`, `day_of_week`, `start_time`, `end_time`); index
(`worker_id`, `day_of_week`). Workforce type, territory, service,
availability and capacity are deliberately **not** stored here — the
workforce type is read from the worker record when operations view a
schedule.

A worker can have any number of blocks, including several on one day
(e.g. Monday 09:00–13:00 and 14:00–18:00).

## API

| Endpoint | Principal | Notes |
|---|---|---|
| `GET /api/v1/worker/schedule?day_of_week=` | worker | Own **active** blocks only, by day then start; no worker id in the path |
| `GET /api/v1/dev/operations/workers/{id}/schedule?day_of_week=` | `dev-operations:<id>` (dev auth only) | Every block, active and inactive, plus `workforce_type` and `worker_active` |
| `PUT /api/v1/dev/operations/workers/{id}/schedule` | `dev-operations:<id>` (dev auth only) | Replaces the schedule (below) |

Times are `"HH:MM"` strings. Workers have no write route (any write
method on `/worker/schedule` is 405) and get 403 on the operations routes,
including for their own id. Customer and quality tokens: 401 on the worker
route (not a worker token, as on every worker route), 403 on the
operations routes. Unknown worker: 404.

### PUT contract

The body is the worker's **whole** schedule; it is idempotent.

```json
{
  "entries": [
    {"day_of_week": 0, "start_time": "09:00", "end_time": "13:00", "active": true},
    {"day_of_week": 0, "start_time": "14:00", "end_time": "18:00"},
    {"day_of_week": 5, "start_time": "09:00", "end_time": "13:00"}
  ]
}
```

- `active` defaults to `true`.
- A listed block that already exists (same day, start, end) is updated in
  place — same id; a new one is created.
- Every existing block **not** listed is **deactivated** (soft). Nothing is
  hard-deleted; putting a block back reactivates its row.
- `{"entries": []}` deactivates the whole schedule.

Response (operations):

```json
{
  "worker_id": "w-1001",
  "workforce_type": "vendor_worker",
  "worker_active": true,
  "entries": [
    {"id": "sched-…", "day_of_week": 0, "start_time": "09:00", "end_time": "13:00",
     "active": true, "updated_at": "2030-01-01T12:00:00+00:00"}
  ]
}
```

## Validation

The whole PUT is rejected (422, nothing written) when:

- `day_of_week` is not an integer 0–6;
- a time is not `HH:MM` 00:00–23:59 (no seconds, no offsets);
- `start_time >= end_time` (this also rules out overnight blocks such as
  22:00–06:00, which are not supported);
- the same block (day, start, end) is listed twice;
- two **active** blocks overlap on the same day (09:00–13:00 and
  12:00–17:00). Adjacent blocks (09:00–13:00 and 13:00–17:00) are allowed.
  Inactive blocks are not part of the plan and are not overlap-checked.

Other responses: unknown worker 404; active blocks for an inactive worker
409 (an all-inactive or empty schedule is accepted). No hours-per-day,
labour-law or overtime rules.

The database enforces day 0–6, start < end, uniqueness and the worker FK;
overlap detection is application-level.

## Evaluation

`app.schedule.service.is_scheduled_for(db, worker_id, at)` → `bool`,
from the persisted schedule **only** (never availability, capacity,
skills, qualifications, territory or dispatch). True when an **active**
block on `at`'s weekday satisfies `start_time <= time < end_time` — start
inclusive, end exclusive, so adjacent blocks never double-count and 13:00
belongs to the 13:00–17:00 block only. Nothing calls it in Module 34.

## Timezone assumptions

Schedule times are wall-clock times in the pilot operating timezone, India
Standard Time (`SCHEDULE_TIMEZONE`, UTC+05:30, no daylight saving). The
backend's instants stay UTC (a naive datetime is UTC, as elsewhere); the
evaluation converts an instant to IST once, explicitly, to compare. Stored
times are never converted. Per-worker and multi-region timezones are a
future concern.

## Audit

Schedule changes are not job state transitions and write no job events.
There is no generic operations audit mechanism, so schedule history is
not part of Module 34 (rows carry `created_at`/`updated_at` only).

## Migration

`0010_worker_schedules` creates the table. Downgrade refuses while
schedule rows exist; to drop them, back up the table and run
`alembic -x discard_worker_schedules=true downgrade 0009_service_territories`.
Offline (`--sql`) downgrade requires the flag.

## Non-goals

No automatic availability changes, no use in dispatch (no exclusion
reason, filter or ranking input), no territory schedules, no separate
employee/vendor rules, no worker self-service, no overnight blocks, no
per-worker timezones, no shift templates, rotas, holidays or date-specific
exceptions, no hours/overtime/payroll rules, no schedule versioning or
audit history, no Flutter UI.

## Future integration possibilities

Later modules may combine worker + territory + service + schedule — e.g. a
rule that a worker must be scheduled at a job's service time. That rule is
not introduced here; `is_scheduled_for` is the building block.
