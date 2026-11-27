# Phase 2.4B — Re-clean business rules and implementation specification

Status: **specification only.** Nothing here is implemented.
- Phase 2.4A (read-only investigation) found the RE_CLEAN_REQUIRED dead end.
- Phase 2.4B recorded the business rules and specified Option B (a linked
  follow-up re-clean job).
- Phase 2.4B.1 recorded the owner's decisions D1–D25 (section 1.2), resolved
  most earlier questions, and marked what is still open (section 12).

Labels used below: **Decided** = recorded decision; **Proposed** = a design
choice that can change at review; **Open** = needs explicit approval.

## 1. Business rules and decisions

### 1.1 Business rules (Phase 2.4B)
| # | Rule |
|---|---|
| R1 | A re-clean is a separate follow-up job **linked** to its original job. |
| R2 | Operations explicitly authorise and explicitly dispatch every re-clean. Never dispatched automatically. |
| R3 | The original worker may do the re-clean if active, eligible, available and within capacity. Operations may choose any other eligible worker. |
| R4 | The customer must confirm the re-clean visit. |
| R5 | If the re-clean also fails quality review, the issue stays open and Operations must decide. There is no automatic loop. |
| R6 | Workload and capacity count the follow-up under the existing rules. The original visit is not counted twice. |
| R7 | The original job keeps its RE_CLEAN_REQUIRED outcome and history. No new status or transition for the original job. |
| R8 | The customer sees the follow-up as related to the original booking, with clear wording. |
| R9 | The customer is not charged again for correcting the original failure. |
| R10 | Worker compensation is governed by a configurable policy. No hardcoded amounts and no duplicate earnings. |
| R11 | Operations coordinate the scheduling and explicitly dispatch the follow-up. |
| R12 | Placeholder evidence is not production-ready evidence for completing a re-clean. |

### 1.2 Decisions (Phase 2.4B.1) and how this spec applies them
| # | Decision | Applied in | Status |
|---|---|---|---|
| D1 | Real, valid evidence is required before a re-clean can pass quality review | §9 | Decided |
| D2 | Enforced at the quality-**pass** boundary | §9, §7 | Decided |
| D3 | The re-clean feature is off by default until real evidence storage, upload, access control and verification exist | §10 | Decided |
| D4 | `mock://` references are never valid production evidence | §9 | Decided |
| D5 | Preserve the original job's existing earnings history | §8 | Decided (nothing to change: no backend earnings exist) |
| D6 | No automatic duplicate earnings for a re-clean | §8 | Decided |
| D7 | No new earnings or payout logic in Phase 2.4C | §8, §14 | Decided |
| D8 | Worker earnings must be controlled by a backend ledger | §8 | Decided. **Conflicts with the current state**: no backend ledger exists (§8). Blocks production enablement, not 2.4C. |
| D9 | Linked follow-up job; the original's history is preserved | §3, §4 | Decided |
| D10 | The follow-up is created in READY_FOR_DISPATCH | §4.1, §5.1 | Decided (applied together with D11: see U1) |
| D11 | Operations validate and explicitly dispatch it | §4.1, §5.1 | Decided (U1: confirm interpretation) |
| D12 | Never dispatched automatically | §4, §13 | Decided |
| D13 | The original worker only if eligible, active, available and within capacity; Operations may choose another eligible worker | §2, §13 | Decided (existing dispatch already does this) |
| D14 | Customer confirmation and quality review are required for the follow-up | §4 | Decided (existing flow) |
| D15 | Repeated failures stay open for an explicit Operations decision; no automatic retry | §4.2 | Decided |
| D16 | No new job statuses or transitions for the original job | §3, §4 | Decided |
| D17 | Linked customer-facing follow-up representation | §5.2, §11 | Decided (exact list/wording: U4) |
| D18 | Customer-facing failure wording is separate from internal notes | §5.2, §11 | Decided |
| D19 | Resolving an issue without a re-clean needs an auditable reason and is never recorded as a quality pass | §4.4, §5.1 | Decided (who may do it, and when: U5) |
| D20 | No arbitrary re-clean cap | §4.2 | Decided |
| D21 | No customer-facing follow-up for legacy jobs without a customer until Operations resolve the case | §5.1 | Decided |
| D22 | Keep reviewer access controls and give reviewers the linked history and evidence | §5.2, §6 | Decided |
| D23 | No new notification integration in this phase | §14 | Decided |
| D24 | Overview alerts count unresolved quality issues correctly | §5.2 | Decided (unit of count: U6) |
| D25 | Derive the chain root from validated parent links | §3.1 | Decided |

## 2. Facts from the current implementation that constrain the design

- **No exit from RE_CLEAN_REQUIRED.** `ALLOWED_FROM` (`app/jobs/transitions.py`)
  has no transition out of it. D16 keeps it that way.
- **One visit per job:**
  - `uq_job_offers_job_id_accepted`: one accepted offer per job;
  - unique `customer_confirmations.job_id` and `quality_reviews.job_id`;
  - `job_checklist_items` primary key (job_id, item_id);
  - single-value visit timestamps.

  A follow-up **job** avoids all of these without changing them (D9).
- **Dispatch** (`app/dispatch/service.py`): a job is dispatchable only when it
  is READY_FOR_DISPATCH and unassigned. `offer_job` makes one offer per call,
  to a chosen worker or the top-ranked candidate. Eligibility, availability,
  capacity, schedule and territory exclusions already apply.
  `previously_offered` only covers rejected/expired offers of the **same**
  job. D13 therefore needs no dispatch change.
- **Workload:** `OPEN_JOB_STATUSES` (`app/availability/service.py`) counts a
  job only while OFFERED…CHECKLIST_COMPLETED. The original job in
  RE_CLEAN_REQUIRED isn't counted, and the follow-up counts like any job. R6
  needs no workload change.
- **Job creation** exists only in customer intake (insert REQUESTED with a
  `requested` event). Operations validation (`validate_customer_job`) locks
  the row, re-runs `validation_failures` (customer active, service known,
  schedule outside `BOOKING_POLICY.min_lead`, territory set and active), then
  moves REQUESTED → VALIDATED → READY_FOR_DISPATCH (`validated`,
  `dispatch_ready`).
- **Issue statuses:** `QualityIssueStatus` has OPEN, ASSIGNED, IN_PROGRESS,
  RESOLVED and CLOSED. Nothing moves an issue out of OPEN today, and the
  `resolved_at` and `resolution_note` columns are unused.
- **Customer privacy:** customers never see the reviewer's reason. The
  customer timeline suppresses `quality_failed` (`SUPPRESSED_EVENTS` in
  `app/customers/projection.py`), and the completion projection only shows
  the customer's own decline reason. The Customer App shows the fixed label
  "Follow-up visit required". This already satisfies D18 for the original job.
- **Earnings:** the backend has no pricing, payment or earnings code.
  - The Worker App's earnings are in-memory mock data (`MockEarningsRepository`
    and `MockEarningsPolicy`) in **both** mock and remote mode
    (`lib/app/app.dart`).
  - `RemoteEarningsRepository` is a placeholder that throws.
  - The app writes a mock entry only when the app itself passes a quality
    review, which in remote mode means only through the dev decision
    simulators.
  - So no backend-controlled earnings exist yet (D8).
- **Evidence:** all evidence references are placeholders (`mock://…`). There
  is no storage and no verification.
- **Unknown events are safe for clients.** The Worker App drops events
  without a status change (`jobEventFromApi`); the customer timeline shows
  only mapped milestones; the Management App humanises unknown event types.
- **Operations actor:** Operations actions are recorded as actor `system`
  with `metadata.requested_by`. There is no `operations` actor type.

## 3. Data model (additive)

New migration `0016_re_clean_follow_up`, revision after
`0015_worker_and_staff_identity`.

### 3.1 `jobs` — two nullable columns
| Column | Type | Meaning |
|---|---|---|
| `re_clean_of_job_id` | `String(64)` FK `jobs.id` ON DELETE RESTRICT | The parent: the job this follow-up re-cleans (the original, or the previous follow-up in a chain) |
| `re_clean_issue_id` | `String(64)` FK `quality_issues.id` ON DELETE RESTRICT | The parent's quality issue this follow-up answers |

Constraints and indexes:
- `CHECK ((re_clean_of_job_id IS NULL) = (re_clean_issue_id IS NULL))`.
- `CHECK (re_clean_of_job_id IS NULL OR re_clean_of_job_id <> id)`.
- `UNIQUE INDEX uq_jobs_re_clean_issue_id (re_clean_issue_id) WHERE re_clean_issue_id IS NOT NULL`:
  an issue produces at most one follow-up, ever. This guards idempotency and
  races.
- `INDEX ix_jobs_re_clean_of_job_id (re_clean_of_job_id)` for the reverse lookup.
- The service enforces that the issue belongs to the parent, and that the
  parent is RE_CLEAN_REQUIRED **at creation** ("validated parent link", D25).

**Chain root (D25):** derived by walking `re_clean_of_job_id` up to the job
with no parent. Links are only created from an existing parent, and a job
can't link to itself, so chains are acyclic by construction. The walk still
stops with an error at a defensive depth limit (proposed: 50), which is not a
business cap (D20). No root column is stored unless implementation shows a
concrete need.

### 3.2 `job_events` — widen the event-type CHECK
New **no-status-change** event types:
| Event | Recorded on | Metadata |
|---|---|---|
| `re_clean_created` | the parent job | `follow_up_job_id`, `issue_id`, `requested_by` |
| `re_clean_failed` | the chain root | `follow_up_job_id`, `issue_id` (the follow-up's new issue) |
| `re_clean_resolved` | the chain root | `follow_up_job_id`, `resolved_issue_ids` |
| `quality_issue_closed` | the issue's job | `issue_id`, `reason`, `requested_by` (D19; only once U5 is answered) |

Events stay append-only. No existing event is renamed or rewritten. A
quality pass is recorded only by the existing `quality_passed` event and is
never used for a closure (D19).

### 3.3 No other schema change
Statuses, transitions, offers, confirmations, reviews, checklist and
evidence tables are unchanged. Evidence-storage columns belong to the
separate evidence track (§9.2).

## 4. Lifecycle and event sequences

### 4.1 Happy path
```
Original J0:  … quality_review_started → quality_failed (QUALITY_REVIEW → RE_CLEAN_REQUIRED; issue I0 OPEN)
Operations:   POST …/operations/jobs/J0/re-clean {issue_id: I0, scheduled_at, …}   (one transaction)
  J1 inserted: requested        (null → REQUESTED; actor system; metadata re_clean_of_job_id, issue_id, requested_by)
  Operations validation (the existing checks, run by this request):
  J1: validated                 (REQUESTED → VALIDATED)
  J1: dispatch_ready            (VALIDATED → READY_FOR_DISPATCH)      ← D10
  I0: OPEN → IN_PROGRESS
  J0: re_clean_created
Operations:   existing explicit dispatch (chosen worker or top-ranked)    ← D11, D12, D13
  J1: offered → accepted → journey_started → arrived → scope_confirmed → started
      → checklist_completed → evidence_submitted → customer_confirmed  (D14)
      → quality_review_started
Quality Reviewer: pass
  → refused (409 evidence_not_verifiable) unless every J1 evidence item is verifiable  (D1, D2, D4)
  → when verifiable: quality_passed (J1 COMPLETED), I0 IN_PROGRESS → RESOLVED, J0: re_clean_resolved
J0 stays RE_CLEAN_REQUIRED (D16); its history is untouched apart from the appended events.
```
- **D10 + D11 (U1):** the follow-up lands in READY_FOR_DISPATCH through the
  **existing** REQUESTED → VALIDATED → READY_FOR_DISPATCH steps and events.
  The Operations create request **is** the validation: it runs the same
  `validation_failures` checks under the same row lock. No new transition is
  needed (`null → READY_FOR_DISPATCH` doesn't exist and isn't added).
  Dispatch remains a separate explicit Operations call.
- J1 uses only existing events and transitions. The existing 14-event
  lifecycle test for a single job is unaffected.

### 4.2 Re-clean fails again (D15, D20)
```
J1: quality_failed (J1 → RE_CLEAN_REQUIRED; new issue I1 OPEN on J1)   [existing behaviour]
J0 (root): re_clean_failed {follow_up_job_id: J1, issue_id: I1}
I0 stays IN_PROGRESS (still unresolved).
```
Nothing happens automatically. Operations decide:
- **another re-clean:** `POST …/jobs/J1/re-clean {issue_id: I1}` creates J2,
  linked to J1/I1. No cap (D20).
- **resolve without a re-clean:** close the issue(s) with a reason (D19, U5).

When a later follow-up passes, every **unresolved** (OPEN or IN_PROGRESS)
issue in its chain becomes RESOLVED in the pass transaction. Closed issues
stay closed.

### 4.3 Customer declines the re-clean visit
Existing behaviour: J1 stays EVIDENCE_SUBMITTED with `customer_declined`, and
the customer may decide again. I0 stays IN_PROGRESS.

### 4.4 Quality issue lifecycle (existing statuses only)
| Status | Meaning | Set by |
|---|---|---|
| OPEN | failure recorded, awaiting an Operations decision | quality fail (existing) |
| IN_PROGRESS | a follow-up exists for it | re-clean creation |
| RESOLVED | a follow-up in its chain **passed** quality review with verifiable evidence | the passing quality decision only |
| CLOSED | resolved **without** a successful re-clean: auditable reason required, never a pass (D19) | the close action (U5) |
| ASSIGNED | not used by this workflow | — |

Issues are never deleted. `resolved_at` and `resolution_note` record the
outcome. For CLOSED, `resolution_note` is the required reason. Every change
is a compare-and-set on the current status.

## 5. API and client contract changes

All changes are additive. No existing field, route or status value changes.

### 5.1 Operations routes (staff realm `operations` grant; dev realm `dev-operations`)
**Create a re-clean:** `POST /api/v1/operations/jobs/{job_id}/re-clean`
(dev: `/api/v1/dev/operations/jobs/{job_id}/re-clean`, re-mounted as in
`app/api/production_routes.py`). Mounted only when the feature flag is on (D3).

Request body (proposed; fields per U3):
```json
{ "issue_id": "issue-…", "scheduled_at": "<ISO-8601>", "estimated_duration_minutes": 90,
  "priority": "high", "note": "internal operations note" }
```
`note` is internal only and never shown to customers (D18).

Responses:
| Code | When |
|---|---|
| 201 | Created: the follow-up job, READY_FOR_DISPATCH, unassigned, no offer |
| 200 | Replay: the issue already has a follow-up **and** the request fingerprint matches |
| 404 | Unknown job; unknown issue; issue not on this job; route not mounted (flag off) |
| 403 | Not an Operations principal |
| 409 `re_clean_exists` | The issue already has a follow-up from a different request (`details.follow_up_job_id`) |
| 409 `not_re_clean_required` | The parent is not RE_CLEAN_REQUIRED (`details.current_status`) |
| 409 `issue_not_open` | The issue is not OPEN (`details.issue_status`) |
| 409 `customer_required` | The parent has no `customer_id` (legacy job, D21). Operations resolve it with the close action (U5) |
| 409 `validation_failures` | The existing checks (customer inactive, service unknown, schedule rule U2, territory missing/inactive) |
| 422 | Invalid body |

Idempotency uses the natural key `re_clean_issue_id` (unique index) plus the
existing `jobs.request_fingerprint`. No Idempotency-Key header (proposed).

**Close an issue without a re-clean (D19):**
`POST /api/v1/operations/quality-issues/{issue_id}/close {"reason": "…"}`.
The reason is required and non-blank. The issue goes to CLOSED with
`resolution_note`, `resolved_at` and a `quality_issue_closed` event. The job
status never changes, and the closure is never a pass. **Who** may call it,
and whether it is allowed while a follow-up is active (IN_PROGRESS), is U5.
Not built until U5 is answered.

### 5.2 Additive read fields
| Surface | Field(s) |
|---|---|
| Operations job (`/operations/jobs`, `/{id}`) | `re_clean_of_job_id`, `re_clean_issue_id`, `follow_up_job_ids`; unresolved-issue support for the overview (D24, U6): an additive filter `unresolved_quality_issue=true` on the job list, or an issue count field |
| Worker job (`/worker/jobs…` `JobResponse`) | `re_clean_of_job_id` (nullable) |
| Quality packet (`/quality/jobs/{id}`) (D22) | `re_clean_of_job_id`; `re_clean_history`: for each earlier job in the chain, its job id, review outcome, failure reason and evidence references. Redacted as today: no customer name, id, address, coordinates or instructions |
| Customer booking list/detail (D17) | On a follow-up: `follow_up_of` (the parent booking id). On a parent: `follow_up` (id and customer stage). Fixed customer wording only, never the reviewer reason or internal note (D18) |

Clients ignore unknown keys. Each client is to be verified in the
implementation phase; the contract fixtures and drift check catch mismatches.

### 5.3 Unchanged
Worker action routes, offers, dispatch, customer confirmation, the quality
review decision contract (it gains one 409 reason, `evidence_not_verifiable`,
for re-clean jobs only), intake and every status value.

## 6. Authorization

| Action | Who |
|---|---|
| Create a re-clean | Operations only. Quality Reviewers, workers and customers get 403 |
| Dispatch the follow-up | Operations (existing routes, explicit) |
| Accept and perform | The offered worker (existing ownership checks) |
| Confirm the visit | The booking's customer (`customer_id` copied; D21 excludes legacy jobs) |
| Quality decision | Quality Reviewer (existing). Packet access unchanged: readable only for jobs under or past quality review, redacted (D22) |
| Close without re-clean | **U5** (role not yet decided) |

## 7. Concurrency and failure handling

- **Create:** one transaction.
  1. `SELECT … FOR UPDATE OF jobs` on the parent; re-check its status, the
     issue's ownership, that the issue is OPEN, and that the parent has a
     customer.
  2. Run `validation_failures` on the new job's values.
  3. Insert the follow-up and its `requested` event inside a savepoint. An
     `IntegrityError` on `uq_jobs_re_clean_issue_id` becomes a replay (same
     fingerprint) or 409 `re_clean_exists`.
  4. Compare-and-set REQUESTED → VALIDATED → READY_FOR_DISPATCH; then the
     issue OPEN → IN_PROGRESS; then `re_clean_created`.

  Any failure rolls back everything.
- **Pass on a follow-up:** the existing `record_quality_decision`
  transaction.
  1. The evidence gate (D2) is checked first; 409 writes nothing.
  2. The existing review compare-and-set and job transition.
  3. Chain resolution: each unresolved issue goes to RESOLVED by
     compare-and-set; `re_clean_resolved` on the root.

  A concurrent issue change is a 409, and nothing is written.
- **Fail on a follow-up:** existing behaviour plus `re_clean_failed` on the
  root, in the same transaction.
- **Close versus create versus pass:** all three lock the parent or issue
  row and compare-and-set the issue status, so exactly one wins.
- **Dispatch, offer and acceptance:** existing guards, unchanged.

## 8. Customer charge and worker earnings (R9, R10, D5–D8)

- **Charge (R9):** no pricing or payment exists, so nothing charges a
  follow-up. Follow-ups are identifiable by `re_clean_of_job_id`, and
  customers can't create them. Any future charging code must treat them as
  non-chargeable. This invariant is recorded here, and 2.4C adds a test that
  creation copies no price-bearing data, since none exists.
- **Earnings:**
  - **D5** holds trivially: the backend has no earnings history to change.
  - **D7:** 2.4C adds no earnings or payout logic in the backend or the
    Worker App.
  - **D6:** in 2.4C a follow-up cannot reach COMPLETED anywhere, because the
    D2 gate refuses every pass until evidence verification exists (§9). So no
    duplicate earnings can arise, including in the Worker App's mock
    in-memory ledger.
  - **D8 conflict:** the decision assumes a backend earnings ledger, and none
    exists. The Worker App currently computes mock entries on the device.
    Before the feature is **enabled**, a backend ledger must exist and define
    how re-cleans are treated: the original visit, the re-clean worker, and
    the same or another worker (B2). The Worker App's mock policy must not be
    the source of truth for production earnings.

## 9. Evidence (R12, D1–D4)

### 9.1 Follow-up track: the pass gate (in 2.4C)
- A quality **pass** of a job with `re_clean_of_job_id` set requires every
  evidence item of that job to be **verifiable**. Otherwise it returns 409
  `evidence_not_verifiable` and nothing is written (D1, D2). A **fail** is
  always allowed.
- Verification goes through a backend `EvidenceVerifier` interface. The 2.4C
  default implementation treats **every** reference as not verifiable,
  because no storage exists, and treats `mock://` as never verifiable in any
  configuration (D4). There is no environment exception (D1 has none).
- So in 2.4C a re-clean can be created, dispatched, performed, confirmed and
  reviewed, and can **fail** again. It can **pass** only in tests that inject
  a test verifier. This is intended (D3).
- The gate covers **re-clean jobs only**. First visits keep their current
  behaviour (placeholders accepted). Changing that would be a new decision.

### 9.2 Evidence-storage track (separate phase; required before enabling)
From Phase 2.2 §4.7, provider-neutral. **No provider is chosen.**
1. A private storage port and adapter (provider decision outstanding).
2. An upload-intent endpoint for the assigned worker: a short-lived
   pre-signed upload limited by type and size, with key
   `jobs/{job_id}/evidence/{uuid}`.
3. Evidence row columns: `storage_key`, `content_type`, `size_bytes`,
   `sha256`, `upload_status` (a separate migration).
4. A submission check: only issued and confirmed-stored keys for that job and
   worker are accepted.
5. Signed, short-lived reads for the assigned worker, reviewers of that job,
   and Operations. Customer access is a separate decision.
6. Retention, audit of uploads and reads, and EXIF/location stripping.
7. Worker App capture and upload queue.
8. A production `EvidenceVerifier` (a stored, hashed, issued key) replacing
   the 2.4C default. Only then can the flag be enabled (D3).

The two tracks meet only at `EvidenceVerifier`. 2.4C does not depend on the
storage track.

## 10. Feature flag, migration and rollback

- **Flag (D3):** `RE_CLEAN_WORKFLOW_ENABLED`, default **false**. When false:
  - the create route (and the close route, once built) is not mounted (404);
  - the new read fields are still served (null or empty), so contracts are
    stable.
- **Proposed hardening (U9):** `create_app` refuses
  `RE_CLEAN_WORKFLOW_ENABLED=true` with `APP_ENV=production` until a
  production `EvidenceVerifier` is configured. This matches how dev auth
  providers are refused in production.
- **Migration `0016_re_clean_follow_up`** adds:
  - the two columns and their FKs;
  - two CHECKs;
  - the partial unique index and the lookup index;
  - the widened `job_events.event_type` CHECK.

  No backfill.
- **Downgrade** refuses while any job has `re_clean_of_job_id`, or any of the
  new event types exists. No discard switch, because removing them would
  delete follow-up jobs or rewrite append-only history.
- **Migration and rollback risks:**
  - **Revision chain:** 0014 and 0015 are uncommitted. 0016 must build on
    their final revision ids. If either is renamed before commit, 0016 must
    be re-pointed. Commit order must be 0014 → 0015 → 0016.
  - **Locking:** replacing the `job_events` CHECK and adding FKs and indexes
    on `jobs` take locks. That is fine at pilot size; for large tables use
    `NOT VALID` then `VALIDATE`, and create indexes concurrently outside the
    migration transaction.
  - **Downgrade is effectively one-way once used:** the refusal is
    deliberate. **Roll back by turning the flag off.** Existing follow-ups
    remain readable and can finish (or fail) through existing routes, and the
    pass gate still applies.
  - **Shared database:** never run against the shared 5432 dev database.
    Verify with `migrate_check.py` (upgrade → compare → downgrade →
    re-upgrade) on the disposable `ecohomely-phase1-test-pg` (port 55432)
    only.
  - **Contract fixtures:** the additive response fields change the exported
    fixtures. All three client copies must be updated together, or the drift
    check fails.

## 11. Client representation (Phases 2.4D/2.4E, after 2.4C)

- **Customer App (D17, D18):**
  - The original booking keeps "Follow-up visit required" and shows the
    linked follow-up's progress once it exists.
  - The follow-up shows the normal stages with re-clean wording and a link
    to the original.
  - Customer wording is fixed text, never the reviewer's reason or the
    internal note.
  - Whether the follow-up is also its own list item is U4.
  - No price is shown or charged.
- **Worker App:** the follow-up appears in the assigned worker's list with a
  "Re-clean of <original>" label, and the original stays RE_CLEAN_REQUIRED.
  The wording after resolution is U7. No styling changes and no earnings
  changes (D7).
- **Management App:**
  - a "Create re-clean" action on RE_CLEAN_REQUIRED job detail (existing form
    components, no styling changes);
  - links in both directions;
  - the follow-up appears in the existing Dispatch Queue;
  - the overview alert counts unresolved issues (D24, U6);
  - the close action only after U5.
- **Notifications:** none (D23).

## 12. Open items

### 12.1 Resolved by D1–D25
Earlier Q1 (D1, D2, D4), Q2 (D3), Q6 (D5–D8; ledger now blocker B2), Q7 cap
(D20), Q9 (D21), Q10 (D22), Q11 (D23), Q12 (D24), Q14 (D25).

### 12.2 Still open (need explicit approval)
| # | Question | Blocks |
|---|---|---|
| U1 | Confirm the D10 + D11 reading: the Operations **create request performs the validation** (same checks, same lock) and lands the follow-up in READY_FOR_DISPATCH through the existing REQUESTED → VALIDATED → READY_FOR_DISPATCH steps. The alternative (create, then call the separate validate route) contradicts D10. | 2.4C create route |
| U2 | Does the customer booking lead time (`BOOKING_POLICY.min_lead`) apply to a follow-up scheduled by Operations, or do re-cleans use their own rule? | 2.4C validation |
| U3 | Which fields are copied, and may Operations change any (package fields that select the checklist, `instructions`, `priority`, duration)? | 2.4C create body |
| U4 | Customer list: is the follow-up also its own item in "My bookings", or shown only inside the original? Exact customer wording. | 2.4E (2.4C only adds the link fields) |
| U5 | Close without re-clean (D19): which role may do it (Operations, Quality Reviewer, both)? Is it allowed while a follow-up is active (IN_PROGRESS), and what happens to that follow-up? Related: can a mistaken, not-yet-dispatched follow-up be withdrawn, given no cancel status exists? | The close route; legacy-job resolution (D21) |
| U6 | D24 unit of count: unresolved **issues** (a failed chain can have two, e.g. I0 IN_PROGRESS and I1 OPEN) or affected **bookings** (chain roots)? | 2.4C read support, 2.4D |
| U7 | Worker App wording for the original job once its chain is resolved | 2.4E |
| U8 | Backend earnings ledger design (D8): treatment of the original visit and the re-clean worker | Production enablement (B2) |
| U9 | Approve the production startup refusal while no production `EvidenceVerifier` exists | 2.4C config |

## 13. Test plan

**Backend (disposable PostgreSQL; SQLite where the suite already supports it)**
1. Transition table: identical to today, and RE_CLEAN_REQUIRED is never a
   source.
2. Create:
   - 201; the follow-up is READY_FOR_DISPATCH, unassigned, with no offer;
   - exact events `requested`, `validated`, `dispatch_ready` on J1 and
     `re_clean_created` on J0;
   - I0 is IN_PROGRESS; copied fields per U3.
3. Create refusals:
   - 403 for Quality Reviewer, worker and customer;
   - 404 for an unknown job, an unknown issue, an issue on another job, and
     with the flag off;
   - 409 for not RE_CLEAN_REQUIRED, issue not OPEN, no customer (D21), and
     validation failures;
   - 422 for an invalid body.
4. Idempotency: an identical retry returns 200 with the same job; a different
   body returns 409 `re_clean_exists`; exactly one follow-up exists.
5. Concurrency (threads, PostgreSQL):
   - two simultaneous creates → one follow-up, one `re_clean_created`;
   - a pass racing an issue change → one wins, nothing partial;
   - close versus create (once U5 is answered).
6. No automatic dispatch: after create the follow-up has zero offers; no
   background work exists.
7. Dispatch (D13): the original worker can be offered the job when eligible,
   available and within capacity, and is excluded by each existing reason.
   Operations can choose another worker.
8. Workload (R6): the follow-up counts OFFERED…CHECKLIST_COMPLETED; the
   original in RE_CLEAN_REQUIRED never counts; no double count.
9. Pass gate (D1, D2, D4):
   - a pass on a re-clean with `mock://` evidence → 409
     `evidence_not_verifiable`, nothing written, still QUALITY_REVIEW;
   - a fail is allowed;
   - first-visit passes are unchanged;
   - the default verifier rejects everything.
10. Full chain with an injected test verifier:
    - exact event sequences for J0 and J1 (§4.1);
    - I0 RESOLVED;
    - J0 still RE_CLEAN_REQUIRED with its history intact.
11. Repeated failure (D15, D20): I0 stays IN_PROGRESS, I1 OPEN,
    `re_clean_failed` on the root, no automatic follow-up; J2 from I1
    resolves I1 and I0 on pass.
12. Customer confirmation is required (D14): a decline keeps the follow-up
    EVIDENCE_SUBMITTED.
13. Root derivation (D25): correct through a chain of three; the depth guard
    triggers on a corrupted link (built directly in the test database).
14. Read fields:
    - Operations links;
    - the worker `re_clean_of_job_id`;
    - the quality packet `re_clean_history`, still redacted (D22);
    - customer links with no reviewer reason or internal note (D18);
    - unresolved-issue count (D24).
15. Append-only: no update or delete of `job_events` on any path.
16. Migration on the disposable DB:
    - upgrade → downgrade → re-upgrade;
    - downgrade refuses with data present;
    - the CHECKs reject both-or-neither and self-link violations.
17. Flag off: route 404, read fields null or empty, all existing suites
    unchanged.

**Regression and contracts**
- Full backend suite (currently 1963), including the unchanged 14-event
  lifecycle test.
- Regenerate fixtures, copy them to all three clients, and run the drift
  check.
- Worker App analyze + tests (909), Customer App tests (314), Management App
  Vitest (487) + typecheck + build. Client code is unchanged in 2.4C, so
  these confirm only that the additive fields are tolerated.

## 14. Phases and scope

### 14.1 Phase 2.4C — smallest safe backend scope (follow-up track)
Prerequisite: answers to **U1, U2, U3, U9** (U6 for the overview read).

In scope:
1. Migration `0016_re_clean_follow_up` (§3, §10) and the flag
   `RE_CLEAN_WORKFLOW_ENABLED=false`, with the U9 production refusal if
   approved.
2. The create route (§5.1) with D21 refusal, idempotency, locking, the
   existing validation chain into READY_FOR_DISPATCH, issue IN_PROGRESS, and
   events.
3. Quality decision changes for follow-ups:
   - the `EvidenceVerifier` pass gate with the reject-all default;
   - `re_clean_failed` on failure;
   - chain resolution and `re_clean_resolved` on a (test-verifier) pass.
4. Additive read fields (§5.2), including the unresolved-issue read support
   (D24), and the root derivation (D25).
5. Backend tests §13 (1–17), regenerated contract fixtures copied to the
   three clients, and the full regression.

Out of scope for 2.4C:
- the close route (until U5);
- Management, Worker and Customer App changes (2.4D/2.4E);
- earnings or payouts (D7);
- evidence storage (§9.2);
- notifications (D23);
- enabling the flag anywhere but tests.

### 14.2 Later phases (each stops for approval)
- **2.4D Management App:** create action, links, overview alert (D24/U6),
  and the close action after U5.
- **2.4E Worker and Customer Apps:** labels, links and wording (U4, U7).
- **Evidence storage track (§9.2):** needs a provider decision; delivers the
  production `EvidenceVerifier`.
- **Earnings ledger (B2/U8):** a backend ledger and re-clean treatment.
- **Enablement:** only after the evidence track, the ledger, and real
  sign-in (Firebase/Entra) tests.

### 14.3 Implementation blockers
| # | Blocker | Blocks |
|---|---|---|
| B1 | No evidence storage or verification: a re-clean can't pass outside tests (D1–D3) | Enabling the feature; not 2.4C |
| B2 | No backend earnings ledger (D8) | Enabling the feature; not 2.4C |
| B3 | U1, U2, U3, U9 unanswered | Starting 2.4C |
| B4 | U5 unanswered | The close route; resolving legacy jobs (D21) |
| B5 | Real Firebase/Entra sign-in not yet tested | Any production use of Operations and Quality routes |

## 15. Phase 2.4C — implementation record (backend)

Decisions applied: U1 (create performs validation in one transaction), U2 (no
customer lead time; past times, the 30-day horizon and the same-local-date
window still refused), U3 (copied fields; the original's exact package
version must still exist unchanged), U9 (production fail-closed start).

| Item | Where |
|---|---|
| Link columns, CHECKs, `uq_jobs_re_clean_issue_id`, `ix_jobs_re_clean_of_job_id`, three event types | `app/jobs/models.py`, `app/jobs/events.py`, `alembic/versions/0016_re_clean_follow_up.py` |
| Create command `POST …/operations/jobs/{id}/re-clean` (flag-gated) and `GET …/operations/quality-issues/summary` | `app/reclean/service.py`, `app/reclean/operations_router.py`, `app/main.py`, `app/api/production_routes.py` |
| Pass gate (`EvidenceVerifier`, default `NoEvidenceStore`; `mock://` never valid) | `app/reclean/evidence.py`, `app/jobs/completion.py`, quality routes |
| Chain: validated parent walk (depth 50, cycle guard), `re_clean_failed` / `re_clean_resolved`, issue resolution | `app/reclean/chain.py` |
| Read fields | `JobResponse.re_clean_of_job_id`; Operations `re_clean_issue_id`, `follow_up_job_ids`; quality `job.re_clean_of_job_id`, `re_clean_history`; customer `follow_up_of`, `follow_up_id` |
| Flag | `RE_CLEAN_WORKFLOW_ENABLED=false` (`app/core/config.py`, `.env.example`) |

Deviations from §5.1 (deliberate):
- The request has no `note` and no duration: the worker events route returns
  full event metadata to the job's worker, so an internal note would leak
  (D18); duration is copied, never overridden (U3).
- The issue's OPEN → IN_PROGRESS compare-and-set runs **before** the insert:
  it is the concurrency guard, and as the first write it keeps the
  savepoint a true nested one on SQLite as well (found by the rollback test).
- The customer field is `follow_up_id` (latest follow-up id), not an object
  with the stage; the client reads the stage from that booking.

Not built (per scope): issue-close route (U5), client apps (2.4D/2.4E),
earnings, notifications, evidence storage.
