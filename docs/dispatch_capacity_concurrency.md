# Dispatch Capacity Concurrency (Module 45)

**Candidate evaluation determines who is eligible to receive an offer;
the commit-time capacity check determines whether the selected worker
can safely receive that offer at that moment.**

**For a given worker, dispatch and authoritative availability/capacity
changes are serialized through the same worker-row lock, so dispatch
cannot commit based on stale worker readiness.**

Code:

- `app/workers/lock.py` — new. `worker_lock` / `lock_worker`: the one
  worker-row lock.
- `app/dispatch/service.py`:
  - `DispatchService.require_capacity` — new;
  - `_readiness_exclusions` — extracted from `evaluate_candidates`, logic
    unchanged;
  - `offer_job` — calls `require_capacity` before any write;
  - `worker_lock` is still importable from here.
- `app/availability/service.py` (hardening pass): `set_availability` and
  `set_max_capacity` take the same lock before writing.

Tests:

- `tests/test_dispatch_capacity_concurrency.py` — SQLite;
- `tests/test_dispatch_capacity_postgres.py` — **real PostgreSQL**, opt-in.

No migration, table, status, event type, ranking, API or response change.

## 1. Problem

Dispatch evaluated each worker's capacity during candidate selection, then
wrote. Two dispatches of **different** jobs could both see worker W at
0 of 1 and both offer W a job. Module 44's guards protect only the job row.
An availability or capacity change committing between evaluation and write
was likewise invisible.

## 2. Existing capacity model (Module 26, unchanged)

- `WorkerCapacity.max_capacity`: operations-set, from 1 to 20. No record
  means `capacity_not_set` (not dispatchable).
- `WorkerAvailability.status`: worker-set (`available`, `unavailable`,
  `on_break`). No record means `availability_not_set`.
- **Workload is derived, never stored** (`workload_for`). It is the number
  of distinct jobs that either:
  - are assigned to the worker in `OPEN_JOB_STATUSES` (`offered`,
    `assigned`, `accepted`, `en_route`, `arrived`, `scope_confirmed`,
    `in_progress`, `checklist_completed`); or
  - have a **live PENDING offer** to the worker.

  Each job counts once.
- `has_capacity = max_capacity is set and workload < max_capacity`.

A pending dispatch offer **already counts** as workload, so no definition
changed. Acceptance turns "pending offer" into "assigned open job", which
leaves workload unchanged.

## 3. Why candidate evaluation alone is insufficient

Evaluation is a read. Anything committed between it and the write,
whether another dispatch, a capacity change or an availability change, is
not seen. A re-check is still racy unless every writer of worker readiness
serialises with it.

## 4. Invariant

1. A dispatch offer commits only if, in the same transaction and under the
   worker's row lock, the worker is available and their workload (Module 26
   definition) is below `max_capacity`.
2. Nothing that changes the worker's readiness can commit between that
   check and the dispatch commit. The writers are another dispatch (adding
   workload), `set_max_capacity` and `set_availability`. Each takes the
   same lock first.

Hence no dispatch can commit beyond capacity, or on availability or
capacity values that are no longer current.

A workload above `max_capacity` can arise only from an explicit capacity
decrease below the current workload. That is existing Module 26 behaviour:
a decrease never revokes work and only limits new offers. Dispatch can
never cause it.

## 5. Commit-time protection

`offer_job`, after selection and **before any write**, calls
`require_capacity(worker_id)`:

1. `lock_worker(worker_id)`;
2. `expire_all()`. This is defensive: rows loaded during evaluation are
   not reused. Tests pass without it, because the session holds no strong
   references to those rows;
3. re-read availability and capacity/workload with the existing
   `availability_for` / `capacity_for`, with no duplicate counter;
4. apply the existing rules (`_readiness_exclusions`, shared with
   evaluation). Any reason gives a 409, and nothing is written.

## 6. Locking strategy and PostgreSQL `FOR UPDATE` behaviour

```sql
SELECT workers.id FROM workers WHERE workers.id = :worker_id FOR UPDATE
```

- It locks the **existing** `workers` row by primary key. There is no lock
  table, synthetic row, advisory lock, Redis or global lock. The row is
  never updated.
- PostgreSQL row locks behave as follows:
  - a second `FOR UPDATE` on the same row blocks until the holder commits
    or rolls back;
  - plain `SELECT`s are not blocked, so evaluation, previews and reports
    proceed;
  - other rows are not affected.
- The holders are:
  - dispatch: `require_capacity`;
  - the capacity write: `PUT /dev/operations/workers/{id}/capacity` →
    `set_max_capacity`;
  - the availability write: `PUT /worker/availability` →
    `set_availability`.
- The lock is held until the request transaction ends (`get_db`
  commit/rollback).
- **READ COMMITTED** (PostgreSQL's default; `Database` sets no isolation
  level): a waiter's statements after the lock see everything the holder
  committed. Under REPEATABLE READ / SERIALIZABLE this pattern would need
  revisiting.

## 7. Transaction order

**Dispatch** (one request transaction):

1. load the job (404);
2. `reconcile`: lazy expiry / reopen. Existing; commits separately if it
   changed anything;
3. validate READY_FOR_DISPATCH, unassigned, no pending offer (409);
4. evaluate and rank candidates (advisory, reads committed state);
5. select a candidate (409 `no_candidate_available` / `exclusion_reasons`);
6. **lock the selected worker row**;
7. **re-read availability + workload + max capacity**;
8. **refuse if not ready** (409, nothing written);
9. guarded job UPDATE → OFFERED (Module 44 guards);
10. INSERT the `offered` event;
11. INSERT the PENDING offer;
12. commit, releasing the lock.

**Capacity / availability write:** lock the worker row → read the row
(`populate_existing`) → update or insert → commit.

## 8. Deadlock considerations

Every lock holder locks **exactly one worker row, first**. Then:

| Transaction | Lock order |
|---|---|
| dispatch | worker row → job row → offer index entries |
| capacity write | worker row → `worker_capacity` row |
| availability write | worker row → `worker_availability` row |
| acceptance / rejection / release / expiry | job / offer rows only, no worker lock |

No transaction takes a worker lock after another lock, and none takes two
worker locks. So there is no lock cycle, and unrelated workers never wait
on each other. Two dispatches of the same job to different workers take
different worker locks. The second then waits on the **job** row, and its
guarded UPDATE matches nothing, which is a 409 (verified on PostgreSQL).

## 9. Error behavior

The existing representation of "this worker cannot receive this job":

```json
409 {"error": {"code": "conflict", "message": "This worker cannot receive this job.",
               "details": {"exclusion_reasons": ["at_capacity"]}}}
```

Reasons: `at_capacity`, `capacity_not_set`, `unavailable`,
`availability_not_set`. Never a 500, `IntegrityError` or driver error, as
asserted in the PostgreSQL tests too.

## 10. Job state behavior

On refusal the job stays READY_FOR_DISPATCH, unassigned, with no offer.
Operations may dispatch again explicitly. There is **no automatic fallback**
to the next worker, because that would offer work nobody chose.

## 11. Event behavior

On success: the existing `offered` event, exactly once. On refusal: none.
No new event types.

## 12. Sequential behavior

A dispatch to a full or unavailable worker is refused at evaluation,
before the lock, as before. A capacity decrease never revokes work.

## 13. Concurrent behavior (all verified on real PostgreSQL)

| Race | Who waits | Result |
|---|---|---|
| dispatch A vs dispatch B, same worker, capacity 1 | B on W's row | A 200; B 409 `at_capacity`; one offer, one event |
| 10 simultaneous dispatches, capacity 1 / 3 | queue on W's row | exactly 1 / 3 succeed, the rest 409 `at_capacity` |
| dispatch to W1 vs dispatch to W2 | nobody | both 200 |
| capacity decrease 2→1 (workload 1), then dispatch | dispatch | dispatch 409 `at_capacity` |
| dispatch, then capacity decrease | capacity write | dispatch 200 (within max 2); the decrease commits after it and sees workload 2 |
| capacity increase 1→2, then dispatch | dispatch | dispatch 200 |
| dispatch, then capacity increase | capacity write | both 200 |
| availability → unavailable, then dispatch | dispatch | dispatch 409 `unavailable` |
| dispatch, then availability → unavailable | availability write | dispatch 200 (worker was available); change commits after |
| availability update (available), then dispatch | dispatch | dispatch 200 |
| on_break → available still uncommitted, dispatch | nobody | dispatch 409 (reads committed state); 200 after the change commits |
| same job to two workers | second on the job row | 200 + 409 "not available for dispatch" |

## 14. Testing: real PostgreSQL vs SQLite

### Real PostgreSQL — `tests/test_dispatch_capacity_postgres.py`

- Opt-in: it runs when `ECOHOMELY_TEST_POSTGRES_URL` names a **disposable**
  database (the schema is dropped and recreated per test). Otherwise it
  is skipped.
- Each test sends real concurrent HTTP requests from threads, through one
  app and one connection pool.
- A holder request is paused **inside** its transaction, after its locked
  write and before commit. The waiter is then observed **blocked in
  PostgreSQL** (`pg_stat_activity.wait_event_type = 'Lock'` on the
  `FOR UPDATE`, or on the job `UPDATE`) before the holder is released. The
  burst tests release 10 requests at once through a barrier.
- Validated on PostgreSQL 15.7 (`postgres:15.7-alpine`, temporary
  container, READ COMMITTED): **13 passed, three consecutive runs.**
- **Negative control:** with `FOR UPDATE` removed, 10 of the 13 fail. The
  burst test then commits several offers to a capacity-1 worker. The three
  that still pass do not depend on the worker lock: different workers,
  uncommitted availability, and the same-job race (which depends on the job
  row lock).

### SQLite — `tests/test_dispatch_capacity_concurrency.py`

- Deterministic interleavings: a real competing `offer_job` in its own
  session, or a direct row change, commits between the loser's evaluation
  and its writes.
- These prove the commit-time re-check logic and the 409 / no-write
  behaviour; disabling the re-check fails 11 of them.
- Executed-SQL checks: one lock statement for the selected worker, taken
  before every dispatch write; the capacity and availability writes take
  the same lock before their UPDATE/INSERT, for their own worker only.
- **Limitation:** SQLite has no row locks, and SQLAlchemy omits
  `FOR UPDATE`. These tests do not show blocking, and two truly parallel
  SQLite requests are not protected. Blocking is proven only by the
  PostgreSQL tests.

## 15. Why no automatic fallback dispatch exists

A loser fails instead of offering the next candidate. A silent fallback
would offer work to a worker the operator did not choose and the ranking
did not put first. Operations re-dispatch explicitly (Module 44).

## 16. Remaining limitations

- Eligibility, territory and schedule are not re-checked at commit. The
  schedule is re-checked at acceptance (Module 38).
- Correctness depends on READ COMMITTED isolation and PostgreSQL row
  locks. SQLite deployments are not protected.
- The PostgreSQL tests are opt-in. They need a disposable database and are
  not run by the default suite.
- `reconcile` still commits lazy expiry separately (Module 29/44
  behaviour).
