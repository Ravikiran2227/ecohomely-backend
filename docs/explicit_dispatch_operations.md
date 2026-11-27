# Explicit Dispatch Operations (Module 44)

**READY_FOR_DISPATCH is a dispatchable state, not an instruction to
dispatch automatically.**

Module 44 adds **no new endpoint and no new dispatch logic**. The existing
`POST /api/v1/dev/dispatch/jobs/{job_id}/offer` (Module 25, extended by
Modules 29, 30, 36 and 37) already is the controlled, explicit operations
action that takes a job from READY_FOR_DISPATCH to OFFERED. Module 44
makes three changes:

- it hardens that action's write-time guard;
- it pins the action's contract with tests;
- it adds this document.

Code change: `app/dispatch/service.py` (`offer_job`: guard + docstring).
Tests: `tests/test_explicit_dispatch_operations.py`.

## 1. Why Module 44 exists

Modules 41–43 can return work to READY_FOR_DISPATCH, through an operations
rejection or a release. Module 44 establishes how such a job gets offered
again: by one explicit operations call through the authoritative dispatch
evaluator. It also confirms that nothing else does it.

### API decision

| Option | Decision |
|---|---|
| New `POST /dev/operations/jobs/{id}/dispatch` wrapper | **Not created.** It would duplicate `offer_job` and add a second route to the same write. |
| Existing `POST /dev/dispatch/jobs/{id}/offer` | **The Module 44 action.** It is operations-only (`OperationsActor`, dev auth), explicit, one job and one offer per call, and all its logic is in `DispatchService`. |
| Existing `POST /dev/dispatch/jobs/{id}/preview` | Read-only ranking for operators (it applies lazy expiry, see §12). |

Request:

```json
{"valid_for_minutes": 30, "worker_id": null, "workforce_type": null}
```

`valid_for_minutes` is required, from 1 to 1440. Leaving out `worker_id`
selects the top-ranked dispatchable candidate. `workforce_type` is an
optional operator filter. Extra fields return 422.

The response is the existing `OfferResultResponse`, unchanged:

- `job`: `JobResponse`, with the resulting status `offered`;
- `offer`: `OfferResponse`, with `id`, `worker_id`, `expires_at` and
  `status: pending`;
- `candidate`: the selected worker's evaluation (Module 25 shape).

## 2. Explicit dispatch principle

Only an operations request to this endpoint creates a dispatch offer.
Nothing in the codebase calls `offer_job`, except that route, because a
job is READY_FOR_DISPATCH. That includes:

- schedulers, triggers and listeners;
- job transitions;
- the Module 29 reopen;
- the Module 41 rejection;
- the Module 43 release;
- the Module 40 report and the preview.

## 3. READY_FOR_DISPATCH meaning

The job is unassigned, has no pending offer, and *may* be offered. It is
reached in three ways:

- the job is created that way;
- Module 29 reopens it after a rejection or expiry;
- Modules 42/43 release a pre-assigned job.

It stays READY_FOR_DISPATCH for as long as nobody dispatches it.

## 4. Dispatch preconditions

Checked on current rows at request time:

1. operations principal (401 no or invalid token; 403 worker, customer or
   quality reviewer);
2. the job exists (404);
3. `reconcile`: due pending offers expire, and an unassigned OFFERED job
   whose offers are all closed reopens (existing Module 29 behaviour);
4. the job is READY_FOR_DISPATCH, unassigned, and has no pending offer.
   Otherwise the result is 409 `{"current_status": …}`;
5. candidates are evaluated and ranked now (§5). No earlier preview,
   Module 40 report, Module 43 response or client data is used;
6. the chosen worker must have no exclusion reason (409
   `exclusion_reasons`), or there must be a dispatchable candidate (409
   `no_candidate_available`).

The write re-checks step 4 itself (§12).

## 5. Candidate evaluation

`DispatchService.preview` → `find_candidates` → `evaluate_candidates` →
`rank_candidates` (`foundation_rank`), the same calls as the preview
endpoint. A test spies on them. Module 44 duplicates none of these:

- skill, qualification or training rules;
- availability or capacity;
- territory or schedule;
- workforce filtering;
- the previously-offered exclusion;
- ranking.

Coverage intelligence (Modules 31–33) is explanatory and is not used for
dispatch.

Ranking (unchanged): active, eligible, available, has capacity, lower
workload, then `worker_id`. There is no proximity, cost, quality,
workforce preference, ratio, fairness, round robin or randomness.

## 6. Schedule rules

`window_coverage` (Modules 36/37) over
[`scheduled_at`, `scheduled_at + estimated_duration_minutes`) gives the
existing reasons: `scheduled_off` (not working at the start) and
`schedule_insufficient` (start covered, window not). Date exceptions
apply. There is no second schedule check.

## 7. Territory rules

A job with a `territory_id` goes only to workers with an active
assignment to that active territory; others get `territory_not_covered`.
A job without a territory is not filtered. Territories are never assigned
or changed by dispatch.

## 8. Workforce rules

No workforce preference: the ranking ignores `workforce_type`. If the
operator sends `workforce_type`, other workers are excluded
(`workforce_type_not_requested`). Otherwise both workforces compete on the
same keys.

## 9. Offer creation

`offer_job` creates the `JobOffer` (PENDING, `expires_at = now +
valid_for`, the job's priority) in the same transaction as the guarded
job update. The job stays unassigned until the worker accepts (Modules
22/38).

## 10. One-pending-offer rule

There are three layers:

1. the precondition (no pending offer);
2. the write-time guard (§12);
3. the unique indexes `uq_job_offers_job_id_pending` and
   `uq_job_offers_job_id_worker_id_pending`.

There is no fan-out or parallel offer. A pending offer that already exists
is preserved, and dispatch is refused.

## 11. Candidate exhaustion

If no candidate is dispatchable, the response is 409:

```json
{"reason": "no_candidate_available", "previously_offered": […]}
```

Nothing is written. The job stays READY_FOR_DISPATCH, with no status
change, cancellation, dummy offer, ineligible pick or retry. This holds
after every worker has declined (Module 29).

## 12. Concurrency

The write is `compare_and_set` READY_FOR_DISPATCH → OFFERED. Its `WHERE`
clause requires:

- `status = 'ready_for_dispatch'`;
- `assigned_worker_id IS NULL`;
- **(Module 44)** `NOT EXISTS (pending offer for the job)`.

| Race (committed after evaluation, before the write) | Result |
|---|---|
| another dispatch won (job OFFERED + its offer) | 409, nothing written |
| a pending offer appeared, job still READY | **409** (before Module 44: the offer insert hit the unique index → 500, rolled back) |
| job moved to another status | 409 |
| job got assigned | 409 |
| two dispatch requests in a row | the second is a 409 `current_status: offered` |

A loser never creates an offer or an event. A failure after the job update
(for example a failed offer insert) rolls the whole request back
(`get_db`; Module 25 test).

Not locked: candidate readiness (schedule, availability, capacity,
eligibility, territory) is evaluated once per request. A change committed
between evaluation and the write is not seen. Acceptance re-checks the
schedule (Module 38). Capacity can be exceeded by concurrent dispatches
of *different* jobs to the same worker (existing limitation).

`reconcile` commits its own lazy expiry / reopen even when the dispatch is
then refused. That is the existing server-clock decision, not part of the
dispatch write.

## 13. Audit / event behavior

There is exactly one event, the existing `offered`
(`ready_for_dispatch` → `offered`):

- actor `system`;
- metadata `{"offer_id", "worker_id", "requested_by": <operator>}`.

No `dispatch_started`, `dispatch_requested` or `candidate_selected`. Offer
outcomes stay governed by the offer lifecycle (`accepted`,
`offer_rejected`, `dispatch_reopened`). Nothing persists the candidate
list or the ranking.

Actor convention: `system` + `requested_by` (Modules 25, 41–43). There is
no operations actor type.

## 14. Why dispatch is not automatic

Dispatching means choosing a worker, and that is an operational decision.
Automatic dispatch would need policies that do not exist yet:

- when to dispatch;
- retry limits and pacing;
- how long to wait between offers;
- what to do at exhaustion;
- workforce mix;
- notification;
- operator override.

Without them it could loop offers through workers or offer work nobody
reviewed. Explicit calls keep each offer attributable to an operator.

## 15. Relationship to Module 43

A Module 43 release ends at READY_FOR_DISPATCH, with no offer and no event
beyond `dispatch_reopened`. Nothing follows until operations call this
endpoint. The released worker is then excluded by the current schedule,
and by `previously_offered` if their offer was rejected or expired.
Tested end to end.

## 16. Limitations

- A dev/operations route (mounted only with dev auth), as are all
  operations actions so far.
- One job per call. The operator chooses `valid_for_minutes`; there is no
  default policy.
- The response's `candidate` exposes the selected worker's readiness
  evaluation (existing Module 25 shape), not the other candidates.
- Readiness is not locked between evaluation and write (§12).

## 17. Future automatic dispatch considerations

Any automatic dispatch would be a separate, explicitly approved module
that calls the same `offer_job`. It would need decisions on:

- triggering (on release / reopen / creation?);
- retry and exhaustion policy;
- offer timeout policy;
- workforce mix (for example employee/vendor ratios);
- ranking signals (distance, quality, cost);
- notifications;
- an audit actor for automated decisions.

None of these exist today.
