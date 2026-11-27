# Schedule-Aware Dispatch Eligibility Foundation (Module 36)

## 1. Objective

Modules 34 and 35 added the weekly worker schedule, date-specific schedule
exceptions and a backend-authoritative `is_scheduled_for(...)`. Until now
they were planning data only. Module 36 makes dispatch candidate evaluation
check whether a worker is scheduled to work at the job's service time.

**Schedule is a dispatch FILTER only.**
**It is NOT a ranking factor.**
**It is NOT availability.**
**It is NOT capacity.**
**It is NOT eligibility.**
**It does NOT create or change job statuses.**

Code: `app/dispatch/service.py` (one exclusion reason, one check). No new
model, route, migration, job status, event type or schedule calculation.

## 2. Relationship between schedule and dispatch

| Layer | Question | Exclusion reason(s) |
|---|---|---|
| Worker active | is the worker active? | `worker_inactive` |
| Requested workforce type | is the worker the requested type? | `workforce_type_not_requested` |
| Offer history (Module 29) | did they already reject / let THIS job's offer expire? | `previously_offered` |
| Territory (Module 30) | do they cover the job's territory? | `territory_not_covered` |
| Eligibility (Module 27) | skill + approved qualification? | `not_eligible`, `skill_inactive`, `training_required` |
| Availability (Module 26) | operationally available now? | `availability_not_set`, `unavailable` |
| Capacity (Module 26) | room for more work? | `capacity_not_set`, `at_capacity` |
| **Schedule (this module)** | **planned to work at the job's service time?** | **`scheduled_off`** |

Each layer is evaluated on its own and reported on its own. A candidate is
dispatchable only when it has no exclusion reason at all.

## 3. Authoritative service datetime

`Job.scheduled_at` (`app/jobs/models.py`) — the job's service time, the
same field the Worker App shows as the job's scheduled time.

- Already in the model, the schema/API (`JobResponse.scheduled_at`) and the
  database; no new field, no migration.
- `DateTime(timezone=True)`, **NOT NULL**: the database guarantees every
  job has one. (There is no customer job-creation API in the backend yet;
  jobs come from the dev seed and operations/test data, all of which set
  it.) The "job without a service time"
  case therefore cannot occur for a job, and no fallback (now, midnight,
  scheduled/not scheduled) was invented.
- Backend convention: instants are UTC (a naive datetime is UTC).

## 4. Schedule evaluation

`DispatchService.find_candidates(job)` passes `service_at=job.scheduled_at`
to the shared `evaluate_candidates(...)`, which, per worker, calls the
existing Module 34/35 evaluator:

```
scheduled = is_scheduled_for(db, worker_id, job.scheduled_at)
```

`is_scheduled_for` stays the single source of truth:

1. The service time is converted once to the operating timezone (IST,
   UTC+05:30 — unchanged; no per-worker/territory/customer timezone).
2. The local date's ACTIVE exception decides first: `day_off` → not
   scheduled; `working_override` → scheduled only inside one of its blocks
   (the weekly blocks for that date are replaced, not merged).
3. Otherwise an ACTIVE weekly block on that weekday.
4. Windows include their start and exclude their end (09:00–18:00:
   09:00 scheduled, 18:00 not).
5. No schedule at all, or only inactive blocks → not scheduled.

The result is kept on the candidate (`Candidate.scheduled`: `True`,
`False`, or `None` when no service time was given — see §11/§14).

## 5. `scheduled_off`

Exactly one new exclusion reason:

`scheduled_off` — *the worker is not scheduled to work at the job's
service time.*

Added only when `is_scheduled_for` returns `False`. It is appended after
the existing reasons, so the existing reasons and their order are
unchanged; a worker can carry it together with any other reason (e.g.
`["unavailable", "scheduled_off"]`).

## 6. Interaction with availability

Independent. Scheduled does not mean available: a scheduled worker who is
`unavailable`/`on_break` is still excluded as `unavailable`, and setting
availability never changes the schedule. Availability models, statuses and
routes are untouched.

## 7. Interaction with capacity

Independent. A scheduled worker at capacity is still excluded as
`at_capacity`. Capacity storage, workload derivation and limits are
untouched.

## 8. Interaction with eligibility

Independent. A scheduled worker without an active skill or an approved
qualification is still excluded (`not_eligible` / `skill_inactive` /
`training_required`). Eligibility logic is untouched.

## 9. Interaction with territory

Independent. A worker must cover the job's territory AND be scheduled.
Territory models and assignments are untouched.

## 10. Ranking behavior

Unchanged. `app/dispatch/ranking.py` is not modified and schedule is not a
ranking key. As with `territory_not_covered` and `previously_offered`, the
ranker orders every candidate on its existing keys; `scheduled_off` only
removes a worker from the dispatchable set without moving anyone. The rank
order with and without the schedule filter is identical (tested), so the
order among workers who pass every filter is exactly the Module 35
behaviour. No schedule proximity, scheduled hours, workforce preference or
ratio logic exists.

## 11. Preview/offer behavior

Both paths go through the same shared evaluation:

`preview` → `find_candidates(job)` → `evaluate_candidates(..., service_at=job.scheduled_at)`
`offer_job` → `preview` (same call) → choose

- Preview lists `scheduled_off` in each candidate's existing
  `exclusion_reasons` field; the response schema is unchanged.
- Offer to an explicit worker who is `scheduled_off`: 409
  `{"exclusion_reasons": ["scheduled_off"]}` (the existing mechanism).
- Automatic offer: the top-ranked candidate with no exclusion reason; if
  nobody is scheduled, the existing 409 `no_candidate_available` and
  nothing is written (job stays `ready_for_dispatch`).
- Re-dispatch after rejection/expiry (Module 29) also only reaches
  scheduled workers.

No logic lives in the routers.

## 12. Audit behavior

Unchanged. No new event type. An exclusion (by schedule or otherwise)
writes nothing. A successful offer still writes the single existing
`offered` event; acceptance/rejection/expiry events are unchanged.

## Coverage / decision intelligence (Modules 31–33)

They reuse `evaluate_candidates` **without a job**, so there is no service
time and the schedule is not evaluated for them (`Candidate.scheduled` is
`None`). Their "currently dispatchable" counts and `reason_counts` are
therefore unchanged and never contain `scheduled_off`. No second,
schedule-aware coverage engine was created, and the shared evaluator was
not given an invented time such as "now". Consequence: coverage reports
dispatchability *excluding* schedule, while a real job's preview/offer
*includes* it, so a worker can be "currently dispatchable" in coverage and
`scheduled_off` for a particular job.

## 13. Test coverage

`tests/test_schedule_aware_dispatch.py` (22 tests):

- scheduled worker dispatchable; window start included
- outside hours (08:59, 18:00 end-exclusive, 20:00) → `scheduled_off`
- `day_off` exception → `scheduled_off` (per worker)
- `working_override` allows dispatch inside its blocks on an otherwise
  unscheduled day; denies outside its blocks even where the weekly
  schedule would allow
- no schedule / only inactive blocks / cleared schedule → `scheduled_off`;
  removing an exception restores the weekly schedule
- schedule does not override availability, capacity, eligibility or
  territory (each still reported; reasons combine)
- rank order identical with and without the schedule filter
- preview and offer agree (explicit offer refused with the same reason;
  automatic offer = preview's first dispatchable)
- nobody scheduled → `no_candidate_available`, no offer, no event
- offer → accept lifecycle and event trail unchanged; preview writes no
  event
- rejection re-dispatch reaches only scheduled workers
- job-less evaluation (coverage, intelligence) is not schedule-filtered

Existing dispatch-related tests (Modules 25–33) were updated only to give
their workers a schedule (`schedule_every_day` in `tests/conftest.py`,
06:00–22:00 IST daily, covering the job times they dispatch) because the
dev seed has no schedules and, by Module 34 semantics, a worker without
one is not scheduled. Their assertions are unchanged.

## 14. Known limitations

- **Dev seed has no schedules.** By Module 34 semantics the seeded workers
  (`w-1001`, `w-2002`) are not scheduled, so in a freshly seeded dev
  backend `job-1005` has no dispatchable candidate until operations PUT a
  schedule (`/api/v1/dev/operations/workers/{id}/schedule`). The seed was
  deliberately not changed: Module 34/35 tests rely on seeded workers
  starting with an empty schedule.
- Coverage/intelligence (Modules 31–33) are not schedule-aware (no job,
  no service time) — see above.
- The schedule is checked at the job's start instant only; the job's
  `estimated_duration_minutes` is not checked against the end of the block.
- One `is_scheduled_for` call per worker (its existing queries) — fine for
  the pilot workforce size; not batched.
- Single operating timezone (IST); per-worker / multi-region timezones
  remain future scope.
- Schedule changes made after an offer is created do not affect that
  pending offer (no reassignment, no background work).
