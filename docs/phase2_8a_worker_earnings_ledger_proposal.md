# Phase 2.8A — Worker earnings: current state, ledger proposal, decisions

**Status: proposal for owner review. Nothing in this document is
implemented.** No ledger table, migration, earnings API or payment code was
created, and no amount, rate, commission, deduction or payout rule was chosen.
The Worker App keeps showing earnings as **not available** whenever it is
connected to a backend.

## 1. What exists today

### 1.1 Decided rules (Phase 2.4B re-clean rules, `docs/phase2_4b_reclean_business_rules.md`)

| Id | Rule | Status |
| --- | --- | --- |
| R9 | The customer is not charged again for correcting the original failure | Decided |
| R10 | Worker compensation is governed by a **configurable policy**: no hardcoded amounts, no duplicate earnings | Decided |
| D5 | Preserve the original job's existing earnings history | Decided (trivial: none exists) |
| D6 | No automatic duplicate earnings for a re-clean | Decided |
| D7 | No earnings/payout logic in Phase 2.4C | Decided |
| D8 | Worker earnings must be controlled by a **backend ledger** | Decided; blocks production enablement (B2) |
| U8 | Ledger design, including how the original visit and the re-clean worker are treated | **Open** |

These are the only financial rules on record. No rate, salary, commission,
payout or tax document exists in any repository. The Worker App's code
comments mention an "ECOHOMELY Employee Handbook", but no such document is
in the repositories, and no value from it is encoded anywhere.

### 1.2 Backend

- **No financial data at all.**
  - No price, charge, payment, payout, commission, deduction, refund, tax,
    GST, invoice, currency or earnings column, table or route exists.
    `tests/test_financial_boundaries.py` (Phase 2.8A) now pins this.
  - The package catalog says "No prices, GST or customer content live here
    yet".
  - The dev seed says "No commercial/earnings values are seeded".
  - Dispatch ranking says commercial terms are not used.
- **Facts a ledger would hang on (authoritative, existing):**
  - `jobs`: id, `customer_id`, `assigned_worker_id`, `service_category`,
    `package_id` / `package_version` / `quantity` (immutable versioned
    catalog), `estimated_duration_minutes`, status, `re_clean_of_job_id` /
    `re_clean_issue_id` (the re-clean chain).
  - `workers`: id, `workforce_type` (`employee` | `vendor_worker`), active.
  - `quality_reviews`: PASSED / FAILED, reviewer, `reviewed_at`. The pass is
    the single moment a job becomes `COMPLETED` (QUALITY_REVIEW → COMPLETED).
  - `quality_issues`: the outcome of a failure (OPEN → IN_PROGRESS while a
    follow-up exists → RESOLVED when the chain passes; CLOSED is not reachable
    yet, see U5).
  - `customer_confirmations`: confirmed / declined.
  - `job_events`: append-only history with actor type and id.
- **No cancellation.** Jobs have no cancelled status. Offers can be
  cancelled, but a job cannot. Refund and cancellation treatment therefore
  has nothing to attach to yet.
- **Staff roles:** `operations` and `quality_reviewer` only. No finance or
  payroll role exists.

### 1.3 Worker App (`ecohomely_worker`)

- **Model (device-side foundation, never authoritative):**
  - `EarningsEntry`: id, workerId, optional jobId, workforceType,
    earningType, status, `Money` (integer minor units, INR), description,
    createdAt, effectiveAt, referenceId, note.
  - `EarningType`: jobEarning, productivityIncentive, qualityIncentive,
    vendorPayout, adjustment, deduction, bonus.
  - `EarningStatus`: pending → approved → payable → paid, plus cancelled
    (PAID and CANCELLED are terminal).
  - `WorkerEarningsSummary`.
- **Policy seam:** `EarningsPolicy`.
  - `MockEarningsPolicy`: arbitrary test amounts. Used **only in mock mode**,
    and labelled "Sample amounts for demonstration — not real earnings or
    payouts".
  - `NoBackendEarningsPolicy`: with a backend, never eligible and never an
    amount.
- **Recording:** `JobsController.passQualityReview` asks the policy for line
  items. With a backend the policy returns none, so nothing is recorded.
- **Reading:** `RemoteEarningsRepository` makes no network calls. Reads throw
  `backendNotConfigured`, writes throw `backendOwned`.
- **UI:** with a backend (`earningsAvailable: false`) the dashboard, the
  earnings screen and job details show "Earnings are not available in the app
  yet." In mock mode they show labelled sample amounts.
- **Contract:** `docs/worker_api_contract.md` reserves `earnings.list`,
  `earnings.listForJob`, `earnings.summary` (read) and `earnings.addEntry` /
  `earnings.updateStatus` (backend-owned), and says "The app never
  calculates amounts".
- **Tests already covering this:**
  - `test/features/earnings/backend_earnings_unavailable_test.dart`: no
    amount with a backend, nothing recorded, no spinner on failure, sample
    label in mock mode.
  - `test/features/jobs/re_clean_job_test.dart`: D6 in the mock policy, no
    earning for a re-clean.
  - `test/core/backend/backend_boundary_test.dart`: the remote repository
    makes no calls.

### 1.4 Customer App and Management App

- **Customer:** no price, payment or refund anywhere. The screens and
  contract say so explicitly ("No price is shown: the booking contract has
  none").
- **Management:** no earnings, payout or finance views.

## 2. Authoritative financial data available today

**None.** The backend is the only possible authority (D8), and it holds no
amount of any kind. Everything a ledger needs about *what happened* exists
and is authoritative: who did which job, when it passed review, re-clean
chains, and workforce type. Everything about *what it is worth* does not.

## 3. Missing functionality

| Area | Missing |
| --- | --- |
| Policy | An approved compensation policy (rates, by workforce type / service / package version / quantity?) and its versioning |
| Backend data | Ledger tables, policy-version table, payout batches (if any), reconciliation records |
| Backend logic | Entry creation on the authoritative trigger, re-clean treatment (U8), adjustments/reversals, approval/payout flow, idempotency |
| Backend API | Worker reads; Management reads, adjustments, approvals, reports |
| Roles | Who may approve, adjust and mark paid (no finance role exists) |
| Worker App | A real `RemoteEarningsRepository`, a backend capability signal for `earningsAvailable`, mapping, and **removal of device-side recording with a backend** (already inert) |
| Management App | Ledger views, adjustment/approval screens, reconciliation reports |
| Customer side | Prices, charges, refunds: entirely absent; separate from worker earnings |

## 4. Proposed ledger architecture (to build once §5 is decided)

### 4.1 Principles

1. **The backend is the only writer** (D8). The Worker App reads only. The
   app's `addEntry` / `updateStatus` stay backend-owned.
2. **Append-only.** Entries are never updated or deleted. A correction is a
   new entry that references the one it corrects. Status is not a mutable
   column on the entry: it is derived from append-only **entry events**,
   because the Worker App's mutable `EarningStatus` cannot be audited after
   the fact.
3. **Integer minor units with an explicit currency.** Never floats.
4. **Every amount names the policy version that produced it**, or the staff
   member and reason for a manual entry.
5. **Exactly once per business fact** (R10, D6): a unique key per trigger.
6. **Disabled until approved:** `EARNINGS_LEDGER_ENABLED` (default off,
   refused in production until a policy version is active). The Worker App
   keeps "not available" until the backend says the ledger is available.

### 4.2 Proposed tables (migration design only; not created)

```
earnings_policy_versions            -- immutable once active
  id               PK (e.g. "epv-2027-01")
  effective_from   timestamptz NOT NULL
  effective_to     timestamptz NULL           -- non-overlapping (exclusion constraint on PostgreSQL)
  rules            JSONB NOT NULL             -- the approved rule set (shape depends on §5.1)
  approved_by_staff_id, approved_at, created_at
  CHECK: no update after approved_at (enforced in code + trigger)

earnings_entries                    -- append-only
  id               PK ("ern-…")
  worker_id        FK workers  RESTRICT
  job_id           FK jobs     RESTRICT NULL  -- null only for non-job entries (if §5.3 allows them)
  entry_type       e.g. job_earning | adjustment | reversal | (others only as decided)
  amount_minor     BIGINT NOT NULL            -- signed: reversals/deductions negative
  currency         CHAR(3) NOT NULL           -- 'INR' unless decided otherwise
  policy_version_id FK earnings_policy_versions NULL  -- required for policy-computed entries
  reverses_entry_id FK earnings_entries NULL  -- a reversal names exactly one entry; UNIQUE
  idempotency_key  VARCHAR NOT NULL UNIQUE    -- see 4.3
  source           'policy' | 'staff'
  created_by       actor type + id
  reason           TEXT NULL                  -- required when source = 'staff'
  effective_at, created_at
  CHECK: source='policy' => policy_version_id NOT NULL
  CHECK: source='staff'  => reason NOT NULL
  CHECK: entry_type='reversal' <=> reverses_entry_id NOT NULL

earnings_entry_events               -- append-only status history (if §5.6 has an approval/payout flow)
  id, entry_id FK, to_status, actor_type, actor_id, reason, created_at
  -- current status = latest event; transitions validated (PAID/CANCELLED terminal)

earnings_payout_batches / items     -- only if payouts are recorded here (§5.6)
```

Downgrade policy (as for evidence): refuse while any row exists, and refuse
an offline downgrade.

### 4.3 Duplicate prevention and idempotency

- The policy entry for a job's completion has idempotency key
  `job:{job_id}:completion:{policy_version_id}`. One quality pass produces at
  most one such entry. A retry, replay or concurrent pass hits the UNIQUE key
  and returns the existing entry.
- **Same transaction as the pass.** The entry is written in the transaction
  that records QUALITY_REVIEW → COMPLETED (`record_quality_decision`), so
  there is never a completed job without its entry, or an entry without a
  completed job.
- **Re-clean chains (D6).** A follow-up re-clean never automatically gets a
  second job earning. What it does get is U8 (§5.5). The key includes the
  chain root, `chain:{root_job_id}:…`, whichever way U8 is decided.
- **Corrections.** A reversal is unique per reversed entry, so the same entry
  cannot be reversed twice. A manual staff adjustment carries a
  client-supplied `Idempotency-Key`, as customer bookings already do.

### 4.4 Adjustments, reversals, refunds

- Correcting an amount means a reversal of the original (negative, same
  magnitude) plus a new entry. The history shows both.
- A refund to a customer is a **customer-side** money movement. It touches
  worker earnings only if §5.4 says so, and then as a reversal or adjustment
  entry, never by editing.
- Cancellation has no job status today, so cancellation entries need the
  cancellation decision first.

### 4.5 Reconciliation and audit

- Invariants checkable by a read-only `ops earnings-reconcile`, in the style
  of the evidence integrity check:
  - every COMPLETED, non-follow-up job has exactly one policy completion
    entry under the active policy at its pass time (or a recorded exemption);
  - no follow-up has an automatic job earning (D6);
  - every reversal points to an existing, unreversed entry;
  - the sum of a worker's entries equals their summary;
  - payout items sum to batch totals.
- **Audit:** entries and events are themselves the audit trail (actor, reason,
  time, policy version). Staff actions are also written as job events on the
  job (e.g. `earnings_adjusted`).

### 4.6 Access

| Principal | May |
| --- | --- |
| Worker (Firebase) | Read **own** entries and summary only (worker from the token, as for jobs). 404 for another worker's entry |
| Operations | Read (reporting); adjustments and approvals **only if §5.8 assigns them** |
| A finance role (proposed, new grant) | Approve, adjust, record payouts — if §5.8 creates it |
| Quality Reviewer | None |
| Customer | None |

### 4.7 Proposed API (draft schemas; not implemented)

Worker realm (Firebase worker; app operation names already reserved):

```
GET /api/v1/worker/earnings?limit=&offset=&from=&to=     earnings.list
  200 {"items": [EarningsEntry], "limit", "offset", "total", "has_more"}
GET /api/v1/worker/jobs/{job_id}/earnings                earnings.listForJob
  200 {"items": [EarningsEntry]}           404 for another worker's job
GET /api/v1/worker/earnings/summary                      earnings.summary
  200 {"currency": "INR", "pending_minor", "approved_minor", "payable_minor",
       "paid_minor", "current_period": {"from", "to", "total_minor"}}
  503 {"error": {"code": "unavailable", "details": {"reason": "earnings_ledger_disabled"}}}
      while EARNINGS_LEDGER_ENABLED is off -> the app keeps "not available"

EarningsEntry = {"id", "job_id"|null, "entry_type", "status",
                 "amount_minor" (signed int), "currency", "description",
                 "effective_at", "created_at", "policy_version_id"|null,
                 "reverses_entry_id"|null}
```

Management (staff realm, roles per §5.8):

```
GET  /api/v1/operations/earnings?worker_id=&job_id=&status=&from=&to=   list + totals
GET  /api/v1/operations/earnings/{entry_id}                               entry + events
POST /api/v1/operations/earnings/{entry_id}/reversal   {"reason"}         Idempotency-Key
POST /api/v1/operations/earnings/adjustments  {"worker_id","job_id"?,"amount_minor","reason"}  Idempotency-Key
POST /api/v1/operations/earnings/{entry_id}/status     {"to_status","reason"?}  (if §5.6 has a flow)
GET  /api/v1/operations/earnings/reports/period?from=&to=                 per-worker totals
```

All of these would be added to the cross-repository contract fixtures, like
every other route.

### 4.8 Worker App integration (once the API exists)

- `RemoteEarningsRepository` calls the three reads, and maps `amount_minor`
  and `currency` to `Money` and `entry_type` and `status` to the app enums.
  The enums are aligned to the decided types, and unknown values are shown
  as-is, not guessed.
- `earningsAvailable` comes from the backend: the summary returning 200
  instead of 503 `earnings_ledger_disabled`. It is not a build flag.
- Remove the app-side recording for remote mode: `passQualityReview` must not
  write. The backend writes during the pass.
- Keep the mock policy and the "Sample amounts" label for mock mode only.

## 5. Decisions required from the owner (exact)

1. **Compensation model per workforce type.** Employees (`employee`): is any
   per-job amount shown at all, or salary plus incentives? Vendor workers
   (`vendor_worker`): a per-job payout to the vendor or to the worker? What
   determines the amount: service, package version, quantity, duration,
   territory, time of day, or a fixed rate?
2. **Commission.** Is there an ECOHOMELY commission or margin on worker or
   vendor payouts? At what rate, on what base, paid by whom, and is it shown
   to the worker?
3. **Deductions and adjustments.** Which kinds are allowed (damage, no-show,
   late arrival, equipment, advances)? Who may create them, is a reason or
   approval required, and are there limits?
4. **Refunds and cancellations.** Customer pricing and payments don't exist
   yet, and jobs cannot be cancelled. When they do: does a customer refund or
   a cancellation (by the customer or Operations, before or after arrival)
   change the worker's earning, and how?
5. **Re-clean compensation (U8).** If the original worker fails and a
   follow-up passes, what does the original worker keep or lose? Is the
   re-clean worker (same or another) paid, and how much? (D6 already rules
   out an automatic duplicate job earning.)
6. **Payout lifecycle.** Is there an approval step (pending → approved →
   payable → paid, as the Worker App foundation models), or are entries
   final at creation? What schedule (weekly, bi-weekly, monthly; cut-off day
   and time zone)? What method (bank transfer, UPI, via vendor)? Is the payout
   recorded in ECOHOMELY or only in an external payroll system?
7. **Tax and invoicing.** TDS on vendor or freelance payments, GST on
   vendor invoices, payslips for employees: what the system must record,
   generate or export, and the retention period for financial records.
8. **Roles.** Who approves, adjusts and marks as paid: Operations, a new
   finance role, or external payroll only? Who may see all workers' earnings
   in Management?
9. **Worker visibility.** Which statuses, amounts and periods a worker sees
   (e.g. pending amounts before approval?), and the "current period"
   definition.
10. **Currency and rounding.** INR only? Rounding rule for any percentage
    (to the paisa, half-up?).
11. **Policy change timing.** Does a new policy version apply by job pass
    time, booking time or scheduled time?

Until these are answered, building the ledger would mean inventing financial
rules, so this phase builds none.

## 6. What Phase 2.8A changed

- Added this proposal.
- Added `tests/test_financial_boundaries.py`, covering established rules
  only:
  - R10 / D7 / D8: no money data and no earnings, payment or price route in
    either the development or the production route table;
  - R9: jobs carry no price-bearing field, so a follow-up re-clean cannot
    inherit a charge. This is the test the Phase 2.4B rules (§8) promised.
- No change to the Worker App: its backend-connected behaviour ("not
  available", nothing recorded) is already implemented and tested.
