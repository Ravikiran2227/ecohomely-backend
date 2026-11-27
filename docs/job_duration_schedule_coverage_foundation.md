# Job Duration vs Worker Schedule Foundation (Module 37)

## 1. Objective

Module 36 checked whether a worker is scheduled at the job's start
(`Job.scheduled_at`). Module 37 checks whether the worker's schedule covers
the job's whole **expected service window**.

Schedule remains a dispatch **filter** only — not a ranking factor, not
availability, capacity, eligibility or territory, and it creates or
changes no job status or event.

**Module 37 does NOT introduce overnight scheduling.**

Code: `app/schedule/service.py` (`window_coverage`, sharing block
selection with `is_scheduled_for`) and `app/dispatch/service.py` (one more
exclusion reason). No migration, model, route or response-schema change.

## 2. Service window definition

From existing authoritative fields only:

```
start = Job.scheduled_at
end   = Job.scheduled_at + Job.estimated_duration_minutes
window = [start, end)
```

- `scheduled_at`: timezone-aware, NOT NULL (UTC convention).
- `estimated_duration_minutes`: NOT NULL with the database check
  `estimated_duration_minutes > 0` (migration `0002`). A zero or negative
  duration cannot be stored, so no job has an empty window. The service
  function refuses an empty/reversed window (`ValueError`) rather than
  reinterpret it.

The window is end-exclusive, like schedule blocks: a 15:00–17:00 job fits
a block ending at 17:00.

## 3. Continuous coverage rule

Both instants are converted once to the operating timezone (IST). Using
the **start date's** working blocks (see §6/§7):

1. Not inside any block at `start` → `scheduled_off`.
2. Otherwise, walking the blocks in start order from `start`, each block
   that contains the current coverage point extends it to that block's
   end. A block starting exactly where coverage ends (adjacent) continues
   it; a gap stops it.
3. Covered if coverage reaches `end`; otherwise `schedule_insufficient`.

| Schedule | Job | Result |
|---|---|---|
| 09:00–17:00 | 10:00–12:00 | covered |
| 09:00–17:00 | 15:00–17:00 | covered (ends on the boundary) |
| 09:00–17:00 | 09:00–11:00 | covered (starts on the boundary) |
| 09:00–17:00 | 16:00–18:00 | `schedule_insufficient` |
| 09:00–17:00 | 18:00–20:00 | `scheduled_off` |
| 09:00–17:00 | 17:00–18:00 | `scheduled_off` (block end is excluded) |
| 09:00–12:00, 13:00–17:00 | 10:00–14:00 | `schedule_insufficient` (gap) |
| 09:00–12:00, 12:00–17:00 | 10:00–17:00 | covered (adjacent) |

Active blocks never overlap (Module 34/35 validation), so the single
ordered walk is exact.

## 4. `scheduled_off`

Unchanged from Module 36: the worker is not scheduled at the job's
**start** time. Decided by exactly the same logic as `is_scheduled_for`
(the two now share `_working_blocks`).

## 5. `schedule_insufficient`

New, and the only other schedule reason: the worker **is** scheduled at
the start, but the complete window `[start, end)` is not continuously
covered. The two reasons are mutually exclusive and are appended after all
other reasons.

## 6. Weekly schedule interaction

With no active exception on the start date, the blocks are that weekday's
ACTIVE weekly blocks. Inactive blocks never cover. No schedule → no
blocks → `scheduled_off`.

## 7. Date exception interaction

Module 35 semantics, for the job's (start) IST date:

- active `day_off` → no blocks → `scheduled_off`;
- active `working_override` → exactly its blocks (replacing the weekly
  ones, not merged); a too-short override → `schedule_insufficient`;
- no active exception → weekly schedule.

No exception type was added.

## 8. Same-day limitation

Coverage is evaluated against one IST calendar date's blocks — the date
the job starts on. Blocks are same-day only (`start < end`, no overnight
blocks; the latest possible end is 23:59).

## 9. Cross-day limitation

A window whose end falls on a later IST date — including one ending
exactly at 00:00 — is **never covered**: `schedule_insufficient` if the
worker is scheduled at the start, `scheduled_off` otherwise. A Monday
late block and a Tuesday early block are not joined. This is a direct
consequence of the existing contract (no block can reach midnight), not
a new rule; overnight/cross-day scheduling is future scope and was not
invented here.

## 10. Availability interaction

Independent. Covered but `unavailable`/`on_break` → `unavailable`; both
problems → both reasons. Availability is untouched.

## 11. Capacity interaction

Independent. Covered but full → `at_capacity`. Capacity is untouched.

## 12. Eligibility interaction

Independent. Covered but not qualified → `training_required` etc.; both
→ both reasons. Skills, qualifications and training are untouched.

## 13. Territory interaction

Independent. Covered but outside the job's territory →
`territory_not_covered`. Territory is untouched.

## 14. Ranking behavior

Unchanged (`app/dispatch/ranking.py` not modified). Like every other
exclusion, `schedule_insufficient` removes a worker from the dispatchable
set without moving anyone: the rank order is identical with and without
the schedule filter (tested). No schedule-length, remaining-hours,
end-time, utilisation or workforce-type ranking.

## 15. Preview/offer behavior

All three paths use the same shared evaluation —
`find_candidates(job)` → `evaluate_candidates(..., service_window=...)`:

- **preview**: reasons appear in the existing `exclusion_reasons`;
- **automatic offer**: first-ranked candidate with no reasons; none →
  the existing 409 `no_candidate_available`, nothing written;
- **named-worker offer**: 409 `{"exclusion_reasons": ["schedule_insufficient"]}`.

Nothing in the routers. No new event, status or reassignment; exclusions
record nothing.

Performance: per candidate and dispatch decision, the start date's blocks
are read **once** (`window_coverage` returns both the start and the window
result); the start is not re-evaluated by a separate `is_scheduled_for`.

## Coverage / intelligence (Modules 31–33)

Not changed and not duration-aware: they evaluate candidates without a
job, so there is no service window (`Candidate.scheduled` and
`schedule_covers_window` are `None`) and "now" is not substituted.
**Job-specific, duration-aware schedule coverage is available only when
evaluating a concrete job.**

## 16. Known limitations

- No overnight / cross-day coverage (§9).
- Single operating timezone (IST).
- `estimated_duration_minutes` is an estimate; no buffer or travel time
  is added.
- Schedule changes after an offer do not affect a pending offer (no
  background work or reassignment).
- The dev seed has no schedules (Module 36 limitation, unchanged), so a
  freshly seeded backend has no dispatchable worker for `job-1005` until
  operations set schedules.
- One schedule read per worker per evaluation; not batched.

## Tests

`tests/test_job_duration_schedule_coverage.py` covers: inside one block;
start/end boundaries; running past the block; one minute over; start
outside; adjacent (two and three) blocks; gaps; inactive blocks; day_off;
working_override covering and too short; override replacing weekly
blocks; Module 36 `scheduled_off` unchanged; the two reasons never
combining; availability, capacity, eligibility and territory still
filtering; unchanged ranking; preview/automatic/named offer agreement;
`no_candidate_available` with nothing written; offer/accept lifecycle and
events; cross-midnight windows; the service function's start result
matching `is_scheduled_for`; refusal of empty/reversed windows; job-less
evaluation not filtered.
