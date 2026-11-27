# Phase 2.8D — Scope-change MVP

Implements the owner-approved MVP direction on top of
`docs/phase2_8b_incident_scope_change_decisions.md`. **Local only**: nothing
was deployed, and no cloud resource or message exists.

## 1. Approved rules and how they were applied

| Rule | Source | Implemented as |
| --- | --- | --- |
| The assigned worker requests on their own job | MVP direction 1 (S-1) | The worker comes from the session; the job from the path. 403 another worker's job; 404 unknown |
| Allowed job stages | **Owner answer (Phase 2.8D):** on site, before evidence — S-1 option (a) | ARRIVED, SCOPE_CONFIRMED, IN_PROGRESS, CHECKLIST_COMPLETED. Otherwise 409 `job_not_accepting_scope_changes` (with `job_status` and `allowed_statuses`); nothing written |
| Operations alone decide; one decision suffices | MVP 2–3 (S-2/S-3) | Staff `operations` grant. `pending → approved | rejected`, final |
| Reasons | **Owner answer (Phase 2.8D):** required to reject, optional to approve | 422 for a rejection without a reason (also a database CHECK). The reason is shown to the worker |
| No price, schedule, assignment, status or dispatch change | MVP 4 (S-4 option a) | The job is never written: no job event, offer, status or field change. No financial field exists (pinned by `tests/test_financial_boundaries.py`) |
| Rejection leaves the job unchanged | MVP 5 (S-5 option a) | Same as above |
| A pending request does not pause the job | MVP 6 (S-6 option a) | No job transition looks at scope changes |
| The job state machine is preserved | MVP 7 | Unchanged (17 statuses; `tests/test_incident_scope_boundaries.py`) |

**Not built (not approved):**
- worker withdrawal or cancellation;
- a customer step;
- notes or evidence on requests;
- linked follow-up jobs;
- any effect on the job.

## 2. API

Worker (Firebase worker; dev worker token in development):

| Route | Notes |
| --- | --- |
| `POST /api/v1/worker/jobs/{job_id}/scope-changes` | `Idempotency-Key` required. Body (unknown fields are 422): `change_type`, `priority`, `title` (1–120), `description` (1–2000), `requested_scope` (1–2000), `requested_quantity` (optional, 1–10000). 201 `pending`; 200 replay (same key and body, answered even after the window closed); 409 key reused for another body |
| `GET /api/v1/worker/jobs/{job_id}/scope-changes` | Own requests for an own job |
| `GET /api/v1/worker/scope-changes` | Own requests, newest first |
| `GET /api/v1/worker/scope-changes/{id}` | Own only (404 otherwise). The decision and its reason, and a history **without staff identities** |

Operations (`/api/v1/operations/…`, Entra `operations` grant;
`/api/v1/dev/operations/…` in development):

| Route | Notes |
| --- | --- |
| `GET …/scope-changes?status=&job_id=&limit=&offset=` | Newest first; the filters only narrow |
| `GET …/scope-changes/{id}` | Request, booked scope (`original_scope`: the job's package label when requested), the job's current status, full audit history, `allowed_decisions` |
| `POST …/scope-changes/{id}/decision` | `{"decision": "approved"|"rejected", "reason"?}`. A compare-and-set on `pending`: of two concurrent decisions exactly one is written, and the other is 409 `already_decided` with nothing written |

## 3. Schema (migration `0022_scope_changes`)

- **`scope_changes`**
  - Columns: id, worker_id → workers, job_id → jobs (RESTRICT), change_type
    (10 values), priority (low / medium / high: an operational signal only),
    status (pending / approved / rejected), title, description,
    original_scope, requested_scope, requested_quantity, idempotency_key,
    request_fingerprint, created/updated/decided_at, decision_reason.
  - CHECKs:
    - type, priority and status values;
    - `decided_at` set exactly when decided;
    - a rejection has a reason;
    - quantity > 0.
  - UNIQUE (worker_id, idempotency_key); indexes on (status, created_at),
    (worker_id, created_at) and job_id.
- **`scope_change_events`** (append-only): `requested` (worker, with the job's
  status) and `decided` (Operations, to_status, reason).
- **Data:** ids and the booked package label only. No customer data and no
  financial field.
- **Downgrade:** refused while any scope change exists; an offline downgrade
  is refused.

## 4. Clients

- **Worker App:**
  - **Sending:** a request is sent from Job Details straight to Operations
    ("Send to Operations"; no draft or customer step), with an
    `Idempotency-Key` reused only for a retry of the same request.
  - **Status:** `pending` shows as "Awaiting a decision by Operations";
    approved or rejected show the reason, and that a decision does not change
    the job.
  - **Errors:** a request outside the on-site window shows why; a failed
    request shows an error and is never treated as sent; the detail screen
    shows an error with a retry instead of an endless spinner.
  - **Hidden with a backend:** evidence, notes and the dev simulators.
  - **Mock mode:** unchanged.
- **Management App:** *Operations → Scope Changes* (Operations role only;
  Quality Reviewers see a role message and nothing is requested):
  - a queue with filters, pagination, and loading / empty / error / retry
    states;
  - a detail page with the booked and requested scope and the audit history;
  - **Approve** and **Reject** (a reason is required to reject, checked before
    sending) offered only while the backend lists them. A refusal, e.g. lost
    to another operator, is shown and nothing is marked done.

## 5. Still open

- Customer approval (S-2 b/c) and multiple approvals (S-3 b).
- Any effect of an approved change: duration or schedule (S-4 b), linked jobs
  (S-4 c), price (needs customer pricing and the earnings decisions of
  Phase 2.8A).
- Whether a worker may withdraw a pending request.
- Evidence and notes on requests.
- Blocking work while a request is pending (S-6 b) — not chosen; work
  continues.
