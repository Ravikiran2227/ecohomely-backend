# Phase 2.8B — Incident and scope-change workflows: decision document

**Status: incident MVP implemented in Phase 2.8C
(`docs/phase2_8c_incident_management_mvp.md`: I-1, I-4, I-6, the Operations
contact for I-3; I-5 only `reported → acknowledged`). Scope-change MVP implemented in Phase 2.8D
(`docs/phase2_8d_scope_change_mvp.md`: S-1 option (a) by owner answer; S-2/S-3
Operations only, one decision; S-4/S-5/S-6 option (a): no job effect).** Originally: no workflow API, table, status or
notification was created. The job state machine is unchanged and pinned by
`tests/test_incident_scope_boundaries.py`. Until the decisions below are made,
the Worker App keeps not offering either feature with a backend ("not
connected — contact your Operations team directly").

## 0. What exists and what is approved

### 0.1 Approved (on record)

| Source | Rule |
| --- | --- |
| `ecohomely_worker/docs/worker_api_contract.md` (Principles) | "The backend owns the business rules … incident escalation and scope approval." The app only displays and collects input |
| Same, §Incidents | Worker: `incidents.list` / `get` (read), `incidents.create`, `addFollowUpNote`, evidence add (write). `incidents.setStatus` and escalation are **backend-owned** |
| Same, §Scope changes | Worker: `scopeChanges.list` / `get` / `listForJob` (read), `create` / `submit` / `addFollowUpNote` (write). `setStatus` and **customer/operations decisions** are backend-owned. **"No pricing data is exchanged."** |
| Same, Worker ownership | Every read and write is scoped to the authenticated worker; another worker's data is `forbidden` / `notFound` |
| Phase 2.4B R9 / R10 / D8 | No re-charge for a re-clean. Compensation only through an approved policy and the backend ledger (none exists: Phase 2.8A) |
| Platform readiness, decision **E** | Incident/scope **backend APIs (or an interim channel)** are an owner decision |

That is the full approved set. The approved principle is "backend-owned";
**who** decides, **how**, and **with what effect on the job** were never
decided.

### 0.2 Implemented as a device-side foundation (not owner decisions)

Earlier Worker App modules built complete *mock* models. Every
non-worker transition is marked "DEV/TEST ONLY — stands in for a future
Operations/Safety/customer decision". They are a useful **interpretation** to
confirm or reject, not approved rules:

- **Incident**:
  - **Types (12):** safetyHazard, propertyDamage, customerDispute,
    accessProblem, unsafeWorkCondition, chemicalIssue, equipmentProblem,
    materialProblem, scopeDispute, customerBehavior, medicalOrEmergency,
    other.
  - **Severity:** low / medium / high / critical, chosen by the worker and
    never derived from the type.
  - **Status:** reported, acknowledged, underReview, actionRequired,
    resolved, closed, cancelled. A worker can only create (`reported`) and
    add notes.
  - **Job link:** optional (`jobId`).
  - **History:** evidence and timeline events are append-only.
  - **Escalation (mock):** created automatically for `critical` severity, or
    for the `medicalOrEmergency` type (destination **Safety** for medical,
    **Operations** otherwise). Status pending, then acknowledged, then
    resolved.
  - **Safety banner:** "seek immediate help through appropriate local
    emergency services. This app does not provide emergency response."
- **Scope change**:
  - **Types (10):** additionalService, serviceUpgrade, quantityChange,
    scopeExpansion, scopeReduction, outOfScopeRequest, materialRequirement,
    customerRequest, workConditionChange, other.
  - **Priority:** low / medium / high, "never used to infer price or payout".
  - **Job link:** required (`jobId`).
  - **Fields:** an original scope reference (display only) and the requested
    scope in the worker's words, plus an optional quantity.
  - **Status:** draft, submitted, customerReview, customerAccepted,
    customerDeclined, operationsReview, approved, rejected, cancelled,
    completed.
  - **Worker actions:** create (draft) and submit (draft to customerReview,
    logging `submitted`).
  - **Decisions:** separate customer and Operations decision records.
  - **Money:** "never stores a final price, earnings, invoice amount".

### 0.3 Not present anywhere

- **Backend:** no incident, scope-change, escalation or notification code;
  no push, SMS or email channel; no on-call or recipient model.
- **Customer App:** no scope-change approval surface.
- **Management App:** `/quality/incidents` and `/quality/issues` exist only as
  "soon" placeholders under the Quality group. That placement is a UI
  placeholder, not an ownership decision.
- **Job state machine** (unchanged):

  ```
  … → ACCEPTED → EN_ROUTE → ARRIVED → SCOPE_CONFIRMED → IN_PROGRESS
    → CHECKLIST_COMPLETED → EVIDENCE_SUBMITTED → QUALITY_REVIEW
    → COMPLETED | RE_CLEAN_REQUIRED
  ```

  - There is no cancelled, hold, paused or incident status.
  - After ACCEPTED, a job cannot be unassigned or reassigned. Operations
    release only covers OFFERED and ASSIGNED.
  - SCOPE_CONFIRMED is the worker's on-site confirmation of the **booked**
    scope; it carries no change.
- **Fixed booking facts:**
  - `package_id` / `package_version` / `quantity`: an immutable, versioned
    catalog.
  - `estimated_duration_minutes`: server-owned.
  - Dispatch and capacity checks use the duration.
- **Evidence storage:** for job evidence only. Uploads are allowed in
  SCOPE_CONFIRMED, IN_PROGRESS and CHECKLIST_COMPLETED. Retention is
  180 days after resolution, with legal holds.

## 1. Incidents

Each decision gives: the existing rule, what is missing, options and their
consequences, API/DB impact, authorization and audit, and tests.

### I-1 Who can create a report?

- **Existing:** the worker can create one (contract: `incidents.create`, write).
- **Missing:**
  - May Operations log one on a worker's behalf, e.g. after a phone call?
  - May a customer report one? There is no customer channel at all.
  - Must a report be tied to a job the worker is (or was) assigned?
- **Options:**
  - **(a) Assigned worker only, job optional:** matches the foundation; the
    smallest change.
  - **(b) (a) plus Operations on behalf of a worker:** needs a reporter field
    and actor audit; useful for phone reports.
  - **(c) Also customers:** a new Customer App surface and its privacy
    rules. A separate project.
- **API/DB:**
  - `POST /api/v1/worker/incidents` with `{type, severity, title,
    description, job_id?}`.
  - `incidents` table: reporter type and id, worker_id, job_id FK nullable,
    type, severity, status, timestamps.
  - If job-linked, the worker must be the job's assigned worker. Statuses are
    to be decided (I-5).
- **Authz/audit:**
  - The worker comes from the token.
  - A `job_id` the worker isn't assigned to returns 403/404 (as for job
    evidence).
  - The creation event records the actor.
  - Idempotency key on create (offline retries).
- **Tests:**
  - create returns the initial status;
  - another worker's job is refused;
  - Operations-on-behalf records the actor (if b);
  - a customer token gets 401;
  - a repeated idempotency key creates one incident.

### I-2 Who receives critical/high reports?

- **Existing:** nothing approved. The foundation's mock escalates `critical`
  and `medicalOrEmergency`, to Safety for medical and Operations otherwise.
  No Safety role exists in the backend (staff roles: `operations`,
  `quality_reviewer`).
- **Missing:**
  - recipients per severity and type;
  - whether a **Safety** role or team exists;
  - whether `high` escalates or only `critical`;
  - coverage hours: 24/7, or business hours plus a fallback.
- **Options:**
  - **(a) Operations receives everything; a critical one also goes to a named
    on-call:** one role, simplest.
  - **(b) New `safety` staff role** for medical/emergency/safety types; a new
    role grant and Management views.
  - **(c) Severity × type matrix** (the foundation's rule): the most
    precise, and the most configuration.
- **Consequences:** whatever is chosen, an alerted recipient must be
  **reachable at the time**. An incident list nobody watches gives workers a
  false sense of escalation. That is why the feature is gated today.
- **API/DB:**
  - `incident_escalations` (incident_id, recipient role or team, created_at,
    acknowledged_by/at);
  - a role `safety` in `staff_role_grants` if (b).
- **Authz/audit:** only the decided roles read incidents in Management. Each
  escalation is an append-only record.
- **Tests:**
  - each severity/type routes as decided;
  - a role outside the routing can't read;
  - an escalation is created once per incident (idempotent).

### I-3 How are recipients alerted?

- **Existing:** nothing. No notification infrastructure in the backend.
  Worker notifications are device-only; "push delivery is future scope".
- **Missing:**
  - the channel(s): Management screen badge, email, SMS, phone call, a
    paging service;
  - the acknowledgement deadline and the escalation chain if it isn't
    acknowledged;
  - what the **worker** sees after reporting.
- **Options:**
  - **(a) Interim, no backend workflow:** show an Operations phone number in
    the app for urgent incidents. This is the decision-E "interim channel".
    Cheapest, real-time, needs only the number.
  - **(b) Management queue plus an email/SMS alert to on-call** for
    critical/high, via an external provider. Needs a provider choice,
    credentials and cloud setup.
  - **(c) Push notifications to a staff app:** a much larger scope.
- **Consequences:**
  - (b) and (c) need the outbox pattern: an alert row in the same transaction
    as the incident, then delivery with retries. Otherwise a crash between
    "saved" and "alerted" loses the alert.
  - An unacknowledged critical report needs a timer-driven re-alert, like the
    maintenance jobs.
- **API/DB:**
  - `notification_outbox` (id, kind, payload refs only, recipient, status,
    attempts, next_attempt_at, delivered_at);
  - a delivery job, scheduled like Phase 2.7 maintenance.
- **Authz/audit:**
  - Alert content names the incident id and severity only: no customer
    personal data in email or SMS;
  - delivery attempts are logged;
  - acknowledgements are attributed.
- **Tests:**
  - an alert is queued in the same transaction;
  - a delivery failure retries with backoff;
  - an unacknowledged alert re-alerts after the deadline;
  - no customer data in the payload.

### I-4 Which roles can change incident status?

- **Existing:** the worker can't (foundation; contract: `setStatus` is
  backend-owned). Nothing says which staff role can.
- **Missing:**
  - Operations, Safety, or Quality Reviewer — and who may close or cancel?
  - May the reporter withdraw a mistaken report (the foundation has
    `cancelled`, staff only)?
- **Options:**
  - **(a) Operations only.**
  - **(b) Operations and Safety (if I-2b), with Safety owning medical/safety
    types.**
  - **(c) Also the Quality Reviewer for quality-related types.** That mixes
    roles that Phase 2.1 deliberately keeps apart: the reviewer is today
    limited to quality review.
- **API/DB:** `POST /api/v1/operations/incidents/{id}/status`
  `{to_status, note}` with compare-and-set on the current status (as for job
  transitions).
- **Authz/audit:**
  - Staff realm, role checked from grants (not token claims);
  - every change is an append-only `incident_events` row (actor, from, to,
    note);
  - a resolution requires a note.
- **Tests:**
  - each permitted role succeeds and the others get 403;
  - the worker can't change status;
  - a stale compare-and-set returns 409 and writes nothing;
  - the history is never rewritten.

### I-5 Which status transitions are allowed?

- **Existing:** none approved. The foundation's seven values have no
  transition table.
- **Missing:** the status set itself (the foundation's, or a smaller one) and
  the allowed transitions; whether `closed` differs from `resolved`; whether
  `cancelled` is a staff action, a reporter action, or both.
- **Options:**
  - **(a) Minimal:** `reported → acknowledged → resolved`, plus `cancelled`
    from reported or acknowledged, with a reason.
  - **(b) The foundation's full set:**
    `reported → acknowledged → under_review ⇄ action_required → resolved →
    closed`, plus `cancelled`. More states mean more UI and reporting.
- **Consequences:** the Worker App already labels all seven. Choosing (a)
  means the app maps or hides the rest.
- **API/DB:**
  - a CHECK constraint on `incidents.status`;
  - a transitions map in code (like `ALLOWED_FROM`);
  - a migration with a refuse-if-rows downgrade (as for evidence).
- **Tests:**
  - every allowed transition works;
  - every other one returns 409;
  - terminal states are final;
  - acknowledged_at and resolved_at are set exactly once.

### I-6 Does an incident pause or block the job?

- **Existing:** no. The job state machine has no hold or pause status
  (`operations_dispatch_context.md` lists `INCIDENT_HOLD` as **not**
  existing). An incident never touches `JobStatus` in the foundation.
- **Missing:**
  - Should a safety incident stop the job (the worker leaves)?
  - What happens to the job then: the visit ends, gets rescheduled, or is
    handled as a re-clean?
  - Note: after ACCEPTED, a job cannot be reassigned today.
- **Options:**
  - **(a) Never affects the job:** Operations handle the job manually
    through existing actions. **No state-machine change.**
  - **(b) A new job status (e.g. a hold), entered by Operations:** changes the
    state machine, dispatch, evidence-upload windows, retention and every
    client. A major decision. Explicitly out of scope until approved.
  - **(c) Block only specific transitions** (e.g. no evidence submission
    while a critical incident is open on the job) without a new status. A
    guard in existing transitions; smaller than (b).
- **API/DB:** (a) none; (b) a new status plus migrations across jobs, events
  and clients; (c) a check in `transition_job`.
- **Authz/audit:** (b) and (c) need attributed hold and release events.
- **Tests:**
  - (a): an incident leaves the job status unchanged;
  - (c): the blocked transition returns 409 with a reason, and is allowed
    after resolution.

### I-7 What evidence and audit history must be retained?

- **Existing:**
  - Job evidence: retention is 180 days from successful resolution, blocked
    by open items and legal holds (`app/evidence/retention.py`), with signed
    reads and an access log.
  - Incident evidence: the foundation keeps it append-only (`mock://`
    references).
- **Missing:**
  - incident photo upload (is the job-evidence pipeline reused, with its
    status windows?);
  - the retention period for incident records and evidence (often longer for
    injuries and damage claims);
  - legal-hold interaction;
  - who may view incident evidence.
- **Options:**
  - **(a) Reuse the evidence pipeline** with a separate `incidents/` prefix
    and its own retention anchor (the incident's resolution).
  - **(b) Text only at first:** no photos until retention is decided.
- **API/DB:**
  - `incident_evidence` (references only, `evidence:<upload id>`);
  - `incident_events` (append-only);
  - the access log is reused (`evidence_access_log`) or a parallel one.
- **Authz/audit:**
  - The reporter and the decided staff roles only;
  - every read is audited, as for job evidence;
  - no customer access unless decided.
- **Tests:**
  - only permitted roles can read;
  - signed reads are audited;
  - nothing is deleted while the incident is open or on hold;
  - cross-incident isolation.

## 2. Scope changes

### S-1 Who can request a scope change?

- **Existing:** the worker can (contract: `scopeChanges.create` / `submit`,
  write); `jobId` is required in the foundation.
- **Missing:**
  - In which job statuses (only after ARRIVED, or also before travel)?
  - May the customer request one (there is no surface for it)?
  - May Operations request one?
- **Options:**
  - **(a) Assigned worker, from ARRIVED until CHECKLIST_COMPLETED** (on site,
    before evidence).
  - **(b) Also customers, via the Customer App:** a new flow.
- **API/DB:**
  - `POST /api/v1/worker/jobs/{job_id}/scope-changes`
    `{type, priority, title, description, requested_scope,
    requested_quantity?}`;
  - `scope_changes` table (job_id FK, worker_id, fields, status, timestamps).
- **Authz/audit:**
  - assigned worker only;
  - a status window check (409 outside it);
  - a creation event;
  - an idempotency key.
- **Tests:**
  - allowed statuses accept;
  - other statuses return 409;
  - another worker gets 403/404;
  - a repeat returns the same request.

### S-2 Who approves or rejects?

- **Existing:** "customer/operations decisions" are backend-owned (contract).
  The foundation flow runs worker, then backend, then Customer App approval,
  then Operations/business engine. Not approved.
- **Missing:**
  - customer only, Operations only, or both;
  - who goes first;
  - whether some types skip the customer (e.g. scopeReduction or
    workConditionChange).
- **Options:**
  - **(a) Operations only:** Operations phones the customer. No Customer App
    work. Fastest.
  - **(b) Customer only, in the Customer App:** needs a new Customer App
    screen, and decisions on notification and response times.
  - **(c) Customer, then Operations:** the foundation's order. The most
    complete, and the longest wait for an on-site worker.
- **API/DB:**
  - (a) `POST /api/v1/operations/scope-changes/{id}/decision`;
  - (b) and (c) also `POST /api/v1/customer/jobs/{job_id}/scope-changes/{id}/decision`;
  - a `scope_change_decisions` table, append-only.
- **Authz/audit:**
  - the booking's customer only, as for confirmation (Firebase, own job);
  - Operations by grant;
  - each decision is attributed, with an optional note;
  - compare-and-set.
- **Tests:**
  - the right principal decides;
  - others get 403;
  - a second decision returns 409;
  - an Operations decision cannot jump ahead of the customer's (if c).

### S-3 Can multiple approvals be required?

- **Existing:** the foundation keeps separate customer and Operations decision
  records (implying two). Not approved.
- **Missing:** whether both are required, for which types, and what happens
  when they disagree.
- **Options:**
  - **(a) A single approver** (follows from S-2 a or b).
  - **(b) Both required for types that add work; one for reductions.**
- **API/DB:** (b) adds a required-approvals rule per type in code, and a
  status that completes only when all are recorded.
- **Tests:** with all combinations of accept and decline, the outcome matches
  the decided rule.

### S-4 Can a request change schedule, price, materials or worker assignment?

- **Existing:**
  - Price: none exists anywhere, and the contract says "no pricing data is
    exchanged" (R9/R10/D8 for money).
  - Package and quantity are versioned and immutable on the job; duration is
    server-owned and drives dispatch capacity.
  - After ACCEPTED, the worker cannot be reassigned.
- **Missing:** for each of schedule, price, materials and assignment, whether
  an approved request changes it, and how.
- **Options:**
  - **(a) Record only:** an approved request changes **nothing** on the job.
    Operations act manually with existing tools, or book a separate job. No
    state-machine, dispatch or price change.
  - **(b) Adjust quantity and duration on the existing job:** the duration
    change affects the worker's schedule capacity and the next jobs. It needs
    a re-validation like Phase 1.x schedule checks, and a rule for conflicts.
  - **(c) Create a linked additional job** (like a re-clean follow-up) for
    the extra work: fits the existing dispatch path; needs pricing rules once
    prices exist.
- **Consequences:** any price effect waits for customer pricing and the
  earnings policy (Phase 2.8A); none exists. Materials have no model at all.
- **API/DB:** (a) none beyond the request; (b) a job update plus re-validation
  events; (c) a `scope_change_of_job_id` link, like `re_clean_of_job_id`.
- **Tests:**
  - (a): an approved request leaves the job untouched;
  - (b): a duration conflict is refused with 409;
  - (c): the linked job is created once (idempotent) and carries no price.

### S-5 What happens to the job when a request is rejected?

- **Existing:** nothing. The foundation stops at `rejected` /
  `customerDeclined` (terminal).
- **Missing:** does the worker continue the **original** scope, or does the
  visit end?
- **Options:**
  - **(a) Continue the original booked scope** (it was already confirmed at
    SCOPE_CONFIRMED). No job change.
  - **(b) Operations decide case by case,** e.g. via a linked incident
    (scopeDispute).
- **API/DB:** (a) none.
- **Tests:** a rejected request leaves the job and its transitions unchanged,
  and the worker sees the outcome.

### S-6 Can work continue while approval is pending?

- **Existing:** nothing. Job transitions do not look at scope changes.
- **Missing:** whether a pending request blocks checklist or evidence
  submission, and whether the worker may start the requested extra work.
- **Options:**
  - **(a) Continue the original scope; extra work only after approval.** No
    blocking. Simple, and the worker isn't stuck waiting.
  - **(b) Block CHECKLIST_COMPLETED while a request is pending:** a guard in
    an existing transition (no new status). It needs a timeout or fallback if
    no one decides.
- **API/DB:** (b) a check in the checklist transition, and a 409 reason
  `scope_change_pending`.
- **Tests:**
  - (a): a pending request doesn't block;
  - (b): submission returns 409 while pending, and succeeds after a decision;
  - the timeout path.

## 3. Recommended minimal path (for discussion, not a decision)

- **Step 1 (smallest, immediately safe):** the **interim channel** for
  incidents (I-3a): an approved Operations phone number shown in the Worker
  App's not-connected notice. It needs only the number.
- **Step 2:** incident intake and Operations review with I-1a, I-2a, I-4a,
  I-5a and I-6a (no job effect), plus a Management queue **and** a real alert
  (I-3b). Do not ship the intake without the alert.
- **Step 3:** scope changes as **record plus Operations decision**: S-1a,
  S-2a, S-4a, S-5a, S-6a. No job, schedule, price or assignment effect.
- **Later:** customer approval (S-2b/c), linked additional jobs (S-4c), job
  holds (I-6b). Each needs its own decision.

## 4. Cross-cutting controls (whichever options are chosen)

- **Realms:**
  - workers through Firebase; staff through Entra with grants from the
    database;
  - customers (if any) only for their own booking;
  - dev routes only with `ENABLE_DEV_AUTH`.
- **History:** append-only event tables. Status changes use compare-and-set
  (a lost race writes nothing). Idempotency keys on creates.
- **Privacy:** no customer personal data in alerts, logs or worker-visible
  incident text beyond what the worker already sees.
- **Contract:** contract fixtures for every new route (Worker, Management,
  Customer).
- **Flag:** a feature flag (default off), like the re-clean workflow, so the
  backend can ship before the clients turn the feature on.

## 5. Phase 2.8B changes

- This document.
- `tests/test_incident_scope_boundaries.py`, on established behavior only:
  - no incident, scope-change, escalation or add-on route exists in the
    development or production route tables;
  - the job state machine has exactly its current 17 statuses, with no hold,
    pause, incident or scope-review status.
- No independent fix was needed. The existing Worker App gating (not offered
  with a backend, every entry point) and its tests already match the only
  approved rule: the backend owns these decisions, and none exist yet.
