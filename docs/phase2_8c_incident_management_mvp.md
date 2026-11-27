# Phase 2.8C — Incident management MVP

Implements the owner-approved MVP direction on top of
`docs/phase2_8b_incident_scope_change_decisions.md`. **Local only**: nothing
was deployed, no cloud resource exists, and no message is ever sent.

## 1. What was approved, and how it was applied

| Decision | Approved direction | Implemented as |
| --- | --- | --- |
| I-1 who reports | Assigned workers, for their own jobs | The worker comes from the session token; `job_id` is required and must be assigned to that worker (403 another worker's job, 404 unknown). No customer or Operations reports |
| I-2 / I-3 urgent handling | The approved Operations contact approach; no pretended notification system | `INCIDENT_OPERATIONS_CONTACT_PHONE` (empty by default). High/critical reports and `GET /worker/incident-contact` return `{"available": true, "phone": …}`, or `{"available": false, "phone": null}` when it is not configured. No number is invented; no SMS, email, push or alert is sent |
| I-4 who changes status | Operations alone | Staff `operations` grant (Entra in production, dev token in development). Workers, Quality Reviewers, inactive staff and customers are refused |
| I-6 job effect | No automatic pause and no new job status | The job's status, assignment, events and offers are never read for change or written. The job state machine is unchanged (17 statuses, pinned by `tests/test_incident_scope_boundaries.py`) |
| Audit | Records, notes and status history auditable | `incident_events` is append-only (report, note, status change; actor type and id, reason). There is no update or delete route |

## 2. Statuses and transitions — partly blocked (I-5)

I-5 offered two candidate status sets and neither was chosen. Only what
**both** share was built:

- statuses: `reported` (the initial status) and `acknowledged`;
- one transition: `reported → acknowledged` (Operations; `acknowledged_at`
  is set once).

`resolved`, `closed`, `cancelled`, `under_review` and `action_required` do not
exist. The API answers 422 for them, and the database CHECK constraint refuses
them. **Blocker:** an incident can be acknowledged but not yet resolved or
cancelled. To add them once I-5 is decided:

1. extend `IncidentStatus` / `ALLOWED_TRANSITIONS` in `app/incidents/models.py`;
2. widen the CHECK constraint in a new migration;
3. map the new statuses in the Worker App (`incident_api_mapping.dart`) and the
   Management App (`INCIDENT_STATUSES`).

Types (12) and severities (low/medium/high/critical) are the Worker App's
existing values.

## 3. API

Worker (Firebase worker; dev worker token in development):

| Route | Notes |
| --- | --- |
| `GET /api/v1/worker/incident-contact` | The approved contact, or `available: false` |
| `POST /api/v1/worker/incidents` | `Idempotency-Key` required. Body: `job_id`, `incident_type`, `severity`, `title` (1–120), `description` (1–2000); unknown fields are 422. 201 created; 200 replay (same key and body); 409 key reused for another body |
| `GET /api/v1/worker/incidents` | Own incidents, newest first, `limit` (1–100) / `offset` |
| `GET /api/v1/worker/incidents/{id}` | Own only (404 otherwise). Own notes, and a history of report and status changes **without staff identities or reasons**. `urgent_contact` for high/critical |
| `POST /api/v1/worker/incidents/{id}/notes` | `Idempotency-Key`; `body` 1–2000 |

Operations (`/api/v1/operations/…` for Entra staff with the `operations` grant;
`/api/v1/dev/operations/…` in development):

| Route | Notes |
| --- | --- |
| `GET …/incidents?status=&severity=&job_id=&limit=&offset=` | Newest first; the filters only narrow (no invented ranking) |
| `GET …/incidents/{id}` | Full record, the job's current status, all notes (worker and internal), the full audit history, `allowed_transitions` |
| `POST …/incidents/{id}/notes` | Internal note (never shown to the worker); `Idempotency-Key` |
| `POST …/incidents/{id}/status` | `{"to_status", "reason"?}`. 409 `invalid_transition`; 409 `stale_status` when another change won (compare-and-set: nothing written) |

## 4. Schema (migration `0021_incidents`)

- **`incidents`**
  - Columns: id, worker_id → workers, job_id → jobs (both RESTRICT), type,
    severity, status, title, description, idempotency_key,
    request_fingerprint, created/updated/acknowledged_at.
  - Constraints: CHECKs on type, severity and status, and acknowledged_at set
    exactly when acknowledged; UNIQUE (worker_id, idempotency_key).
  - Indexes: (status, created_at), (worker_id, created_at), job_id.
- **`incident_notes`** (append-only): author_type / author_id, body; UNIQUE per
  (incident, author, key).
- **`incident_events`** (append-only): event_type (reported / note_added /
  status_changed), from/to status, actor, note_id, details (reason / severity),
  created_at.
- **Personal data:** ids only. No customer name, address, phone or location is
  stored.
- **Downgrade:** refused while any incident exists (it would lose safety
  reports and their audit history); an offline downgrade is refused.

## 5. Clients

- **Worker App:**
  - The incident screens use the backend when connected. A report needs its
    job (reachable from Job Details), and is sent with an `Idempotency-Key`
    reused only for a retry of the same report.
  - A failed submission shows an error and is never treated as filed.
  - High/critical incidents show the approved contact ("call Operations now;
    the app does not alert anyone"), or say that none is set up.
  - With the backend there is no device-side history, mock escalation,
    incident evidence (I-7 is open) or dev status simulator.
  - Mock mode is unchanged.
- **Management App:** *Quality → Incidents* is now the Operations queue
  (Operations role only), with:
  - filters, pagination, and loading / empty / error / retry states;
  - a detail page with all notes and the audit history;
  - an internal-note form (same key on retry);
  - an **Acknowledge** action shown only when the backend lists it.

  A refusal is shown and nothing is marked done.

## 6. Still open

- **I-5:** resolution and cancellation (above).
- **I-2:** a Safety role and recipients by type; **I-3:** real alerting
  (outbox, provider, acknowledgement deadlines). Both are out of scope until
  decided.
- **I-7:** incident evidence and retention.
- **Contact number:** the real Operations number must be set
  (`INCIDENT_OPERATIONS_CONTACT_PHONE`) per environment. It is not chosen here.
- **Scope changes:** the next phase.
