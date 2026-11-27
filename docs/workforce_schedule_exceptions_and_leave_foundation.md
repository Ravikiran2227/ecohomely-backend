# Workforce Schedule Exceptions & Leave Foundation (Module 35)

## Purpose

Module 34 answers *"What is this worker normally scheduled to work?"* (a
weekly pattern). Module 35 answers *"Does a specific calendar date override
that normal schedule?"* — for planned leave, holidays, one-off days off,
one-off working days and date-specific hour changes.

Code: `app/schedule/` (models, service, router — extended, not
duplicated), migration `0011_worker_schedule_exceptions`.

**DAY_OFF is a scheduling exception, not an attendance or leave approval record.**
**Schedule exceptions do not automatically change availability.**
**Module 35 does not affect dispatch.**

## Weekly schedule vs exception

| Layer | Meaning |
|---|---|
| Weekly schedule (Module 34) | the normal recurring pattern, per weekday |
| Schedule exception (this module) | an override for one calendar date |
| Availability (Module 26) | the worker's current operational state |
| Capacity (Module 26) | current workload capacity |
| Eligibility (Module 27) | qualification for a service |

None of these is merged with another or changed by an exception.

## Exception types

Stored as lower-case values, like every enum in this backend:

| Spec name | Value | Meaning | Blocks |
|---|---|---|---|
| DAY_OFF | `day_off` | non-working that date, whatever the weekly schedule says | none (times are rejected) |
| WORKING_OVERRIDE | `working_override` | that date's working hours are exactly its blocks, instead of the weekly ones | one or more |

Leave is represented as `day_off` with a `reason` such as `"leave"`; there
is no separate leave workflow, approval state or balance.

## Precedence / evaluation

`app.schedule.service.is_scheduled_for(db, worker_id, at)` — the single
Module 34 evaluator, extended:

1. Convert `at` to the operating timezone (IST); take its local date and time.
2. If the worker has an **active** exception for that date:
   - `day_off` → **false**;
   - `working_override` → **true** only inside one of its blocks.
3. Otherwise → the Module 34 weekly schedule for that weekday.

Windows are `[start, end)`: 09:00–13:00 → 09:00 yes, 12:59 yes, 13:00 no.
Inactive exceptions are ignored, exactly as if none existed. Evaluation
reads the schedule tables only — never availability, capacity, skills,
qualifications, territory, dispatch, jobs or offers.

Examples (weekly: Monday and Wednesday 09:00–18:00, Saturday 09:00–13:00):

| Date | Exception | Result |
|---|---|---|
| Mon 2026-10-12 | `day_off` | not scheduled all day |
| Wed 2026-10-14 | `working_override` 10:00–14:00 | scheduled 10:00–14:00 only (not 09:00–10:00 or 14:00–18:00) |
| Sat 2026-10-17 | `working_override` 14:00–18:00 | scheduled 14:00–18:00 only |
| Mon 2026-10-19 | none | weekly: 09:00–18:00 |
| Mon 2026-10-12 | `day_off`, then deleted | weekly: 09:00–18:00 |

## API

| Endpoint | Principal | Notes |
|---|---|---|
| `GET /api/v1/worker/schedule/exceptions?from_date=&to_date=` | worker | Own **active** exceptions by date; identity from the token |
| `GET /api/v1/dev/operations/workers/{id}/schedule/exceptions?from_date=&to_date=&include_inactive=` | `dev-operations:<id>` | Active exceptions; `include_inactive=true` adds replaced/removed ones |
| `PUT /api/v1/dev/operations/workers/{id}/schedule/exceptions/{YYYY-MM-DD}` | `dev-operations:<id>` | Creates or replaces that date's exception |
| `DELETE /api/v1/dev/operations/workers/{id}/schedule/exceptions/{YYYY-MM-DD}` | `dev-operations:<id>` | Deactivates that date's active exception; returns it; 404 if none |

`from_date`/`to_date` are inclusive. Dates are strict `YYYY-MM-DD`.

PUT bodies:

```json
{"exception_type": "day_off", "reason": "leave"}
```

```json
{"exception_type": "working_override",
 "blocks": [{"start_time": "09:00", "end_time": "13:00"},
            {"start_time": "14:00", "end_time": "18:00"}]}
```

Response:

```json
{"id": "schedx-…", "worker_id": "w-1001", "exception_date": "2026-10-14",
 "exception_type": "working_override", "reason": null, "active": true,
 "blocks": [{"start_time": "09:00", "end_time": "13:00"},
            {"start_time": "14:00", "end_time": "18:00"}],
 "updated_at": "2026-10-08T12:00:00+00:00"}
```

PUT semantics: an identical repeat changes nothing (same id). Otherwise
the date's current active exception, if any, is **deactivated** (kept) and
the new one created — so there is always at most one active exception per
worker and date, and a `day_off` and a `working_override` never coexist.
Nothing is hard-deleted; DELETE only deactivates. The weekly schedule is
never touched. No bulk calendar management, versioning or approvals.

## Validation

All checks run before any write; a rejected PUT changes nothing (422):

- the date is not a strict `YYYY-MM-DD` calendar date (e.g. `2026-02-30`);
- `exception_type` is not `day_off` or `working_override`;
- `day_off` with any blocks or times;
- `working_override` with no blocks;
- a time not `HH:MM` 00:00–23:59; `start_time >= end_time` (no overnight
  blocks);
- a block listed twice; blocks overlapping (09:00–13:00 and 12:00–17:00).
  Adjacent blocks (09:00–13:00 and 13:00–17:00) are allowed.
- `from_date` after `to_date` on a list.

Also: unknown worker 404; `working_override` for an inactive worker 409
(`day_off` is accepted). Past and future dates are both allowed — operations
may correct history. No maximum hours, labour-law or overtime rules.

Database: worker FK (cascade), type CHECK, a partial unique index allowing
one **active** exception per worker + date, an index on (worker, date);
blocks: FK to the exception (cascade), `start_time < end_time`, unique
block per exception. Overlap detection is application-level.

## Timezone / date semantics

`exception_date` is a calendar date in ECOHOMELY's operating timezone,
India Standard Time (UTC+05:30, `SCHEDULE_TIMEZONE`, as in Module 34). It is
stored as a plain date and never converted. An instant is converted to IST
once to find its local date and time (a naive datetime is UTC, the backend
convention) — so 2026-10-11 18:30 UTC belongs to the 2026-10-12 exception.
Multi-region timezones are a future concern.

## Authorization

- Worker: reads own exceptions only (no worker id accepted); any write
  method on the worker route is 405; operations routes are 403, even for
  their own id.
- Customer / quality: 401 on the worker route (not a worker token, as on
  every worker route), 403 on the operations routes.
- Operations (`dev-operations:<id>`, dev auth only): read and write any
  worker's exceptions.

## Not attendance, not dispatch

A past exception is only a corrected plan: it says nothing about whether
the worker actually worked. Exceptions write no job events and change no
availability, capacity, qualification, territory, job or offer. Dispatch,
ranking, workload and offers are unchanged; existing pending offers stay
as they are.

## Migration

`0011_worker_schedule_exceptions` creates both tables. Downgrade refuses
while exception rows exist; to drop them, back up both tables and run
`alembic -x discard_worker_schedule_exceptions=true downgrade 0010_worker_schedules`.
Offline (`--sql`) downgrade requires the flag.

## Non-goals

Leave approval workflows, leave balances or accrual, HR records,
attendance, clock-in/out, overtime, payroll, notifications, bulk calendars,
recurring holidays, overnight blocks, per-worker timezones, exception
history beyond deactivated rows, worker self-service, and any use in
dispatch or availability.

## Future integration possibilities

A later module may decide how the evaluated schedule (weekly + exceptions)
affects operations — for example, whether a worker must be scheduled at a
job's service time — or add leave workflows on top of `day_off`. None of
that is introduced here.
