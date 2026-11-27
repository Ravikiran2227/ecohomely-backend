# Phase 2.5C — Azure evidence storage and the raw upload lifecycle

Status: implemented in code and tested against an in-memory fake of the
Azure SDK (real SAS generation, offline). **Not verified against a real
Azure storage account** — no cloud resource exists yet. Flags unchanged:
`RE_CLEAN_WORKFLOW_ENABLED=false`, `EVIDENCE_STORAGE_REQUIRED=false`,
`EVIDENCE_STORAGE_PROVIDER=none` by default.

Builds on `docs/phase2_5b_evidence_core.md`.

## 1. Raw upload lifecycle

```
intent ─► signed create-only PUT ─► incoming/{job}/{upload}   (raw, private, never evidence)
complete (row locked):
  read raw ─► validate/decode ─► strip metadata ─► re-encode JPEG ─► SHA-256
  ─► duplicate check ─► write evidence/{job}/{upload}.jpg ─► read back + compare hash
  ─► CAS pending→verified ─► COMMIT ─► (re-lock) delete raw ─► audit incoming_deleted
```

| Situation | Outcome |
| --- | --- |
| Storage unreachable, write fails, write lost, stored bytes differ | 503 (`evidence_storage_unavailable` / `evidence_integrity_unconfirmed`); still `pending`; raw kept; attempt counted and committed; `completion_failed` audited |
| Unexpected decoder crash | 503 `evidence_processing_failed`; same as above |
| Commit fails after the processed copy was written | raw kept (deletion happens only after commit); retry re-processes and overwrites the unverified copy |
| Raw deletion fails after commit | upload stays `verified`; raw removed by the next completion call or the raw cleanup |
| Retry limit (`EVIDENCE_MAX_COMPLETION_ATTEMPTS`, default 5) | 409 `upload_retry_limit_reached`; upload expires; raw quarantined, then cleaned |
| Invalid content (U10) / duplicate (U3) | `rejected`; raw kept in quarantine (`EVIDENCE_QUARANTINE_HOURS`, default 72) |
| Not completed before `expires_at` | `expired`; raw quarantined |
| Repeated / concurrent completion | serialised by a row lock (PostgreSQL); verified once, raw deleted once, one audit each |
| Client re-uploads to a still-valid link after deletion | the cleanup checks once after the link expires and deletes again if present |

A raw object is never evidence: there is no read link for `incoming/`,
submission accepts only `verified` uploads, and the verifier reads only
`evidence/…` objects.

`app.evidence.lifecycle.cleanup_raw_uploads(db, storage, now=…, limits=…, batch=200)`
expires stale pending uploads and deletes due raw objects, bounded per run,
stopping at the first storage outage. It never touches `evidence/…`.
**It is not scheduled in this phase.** Proposed: an hourly Azure Container
Apps Job under the backend's managed identity (needs approval).

Migration `0018_evidence_raw_lifecycle` (additive): `upload_url_expires_at`,
`completion_attempts`, `last_failure_reason`, `incoming_deleted_at`, an index,
and audit actions `completion_failed`, `incoming_deleted`.

## 2. Azure adapter (`app/evidence/azure_blob.py`)

| Port operation | Azure | Notes |
| --- | --- | --- |
| `signed_upload` | user-delegation SAS, `sp=c`, `sr=b`, `spr=https`, ≤ 15 min | create-only: the raw object can't be overwritten, read or deleted via the link; only `incoming/` keys |
| `read` | Get Blob Properties + ranged Get Blob | never more than `max_bytes` |
| `write` | Put Blob, `overwrite=True`, `validate_content=True` (MD5) | `Cache-Control: private, no-store`; only the row-lock holder writes |
| `head` | Get Blob Properties | |
| `signed_read` | user-delegation SAS, `sp=r`, `sr=b`, `spr=https`, ≤ 15 min | `rsct=image/jpeg`, `rscd=inline; filename=…`, `rscc=private, no-store` |
| `delete` | Delete Blob (incl. snapshots), idempotent | **refuses anything outside `incoming/`** |

- Credential: `ManagedIdentityCredential` (system- or user-assigned via
  `EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID`); `AzureCliCredential` only
  outside production. No account key, connection string or SAS token is ever
  read; the factory refuses to start if `AZURE_STORAGE_CONNECTION_STRING`,
  `AZURE_STORAGE_KEY`, `AZURE_STORAGE_ACCOUNT_KEY`, `AZURE_STORAGE_SAS_TOKEN`,
  `AZURE_CLIENT_SECRET` or `AZURE_CLIENT_CERTIFICATE_PATH` is set.
- The user delegation key is cached (6 h), refreshed 1 h before expiry.
- Startup makes no network call.
- SDK errors become `EvidenceStorageUnavailable(<operation>)` with no cause
  attached, so no URL, token or provider message reaches logs or responses.
  The SDK's HTTP logging policy is set to WARNING.
- Settings: `EVIDENCE_STORAGE_PROVIDER=azure_blob`,
  `EVIDENCE_AZURE_ACCOUNT_URL` (https, no path/query/credentials; in
  production exactly `<account>.blob.core.windows.net`),
  `EVIDENCE_AZURE_CONTAINER` (default `evidence`),
  `EVIDENCE_AZURE_CREDENTIAL` (`managed_identity` required in production).

## 3. Access control and audit

| Principal | Upload | Signed read |
| --- | --- | --- |
| Assigned worker (Firebase) | own job, `scope_confirmed` / `in_progress` / `checklist_completed` | own job |
| Other worker | 403/404 | 403/404 |
| Operations (Entra `operations`) | — | any job |
| Quality Reviewer (Entra `quality_reviewer`) | — | jobs with a quality review |
| Customer | — (401) | — (no route) |

Evidence of another job is 404 through any job path. `mock://` and
other legacy references are 409 `evidence_not_viewable`. Every issued read is
an `evidence_access_log` row (`signed_read_issued`, actor type + id, TTL);
upload outcomes, failures and raw deletions are logged there too. Phase 2.6:
reads refused to an authenticated principal of the route's role are
`signed_read_denied` rows (`docs/phase2_6_backend_workflow_completion.md`). Downloads
made with a link are not seen by the backend — enable Azure Storage
diagnostic logs (StorageRead) to record them.

## 4. Retention and legal holds (no deletion) — approved policy

`app/evidence/retention.py` `deletion_blockers()` is read-only and used by
nothing that deletes:

- normal job: 180 days (`EVIDENCE_RETENTION_DAYS`, minimum 180) from its
  successful quality-review resolution (the passed review's decision time);
- re-clean chain: 180 days from the resolution of the entire chain (every
  final job completed with a passed review; anchor = latest passed review);
- any open review, quality issue or follow-up in the chain, or an unreleased
  legal hold on a chain job or its customer: blocked;
- unresolved / stuck jobs: `operations_review_required` — flagged for
  Operations, never deletable automatically.

The job's last-update time is not an anchor. Legal-hold APIs and the
retention deletion workflow are not built; no automatic deletion exists.

## 5. Cloud provisioning still required (needs approval)

1. Storage account (StorageV2, LRS/ZRS) in the chosen region:
   `allowBlobPublicAccess=false`, `allowSharedKeyAccess=false` (forces Entra +
   user-delegation SAS), `minimumTlsVersion=TLS1_2`, HTTPS only, infrastructure
   encryption optional; blob soft delete + container soft delete (e.g. 14 days);
   versioning optional.
2. Private container `evidence` (public access: none).
3. Lifecycle management rule = `app.evidence.lifecycle.azure_lifecycle_policy("evidence", limits)`
   (with defaults: base block blobs with prefix `evidence/incoming/`, delete
   after 7 days from creation). It is a backstop only: always longer than the
   application keeps a raw object (pending TTL + link TTL + quarantine + 3
   days margin), never matching `evidence/evidence/`;
   `check_azure_lifecycle_policy` refuses any rule that could reach verified
   evidence or is too short. Re-generate it if the TTL/quarantine settings change.
4. Backend identity: system- or user-assigned managed identity on the
   Container App, with **Storage Blob Data Contributor scoped to the
   `evidence` container** (read/write/delete objects) and **Storage Blob
   Delegator on the storage account** (requesting a user delegation key is an
   account-level action). No other role; no key access.
5. Container App settings: `EVIDENCE_STORAGE_PROVIDER=azure_blob`,
   `EVIDENCE_AZURE_ACCOUNT_URL`, optionally
   `EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID`. No secrets.
6. Network: public endpoint restricted to HTTPS is required for mobile
   uploads via SAS (or a front door); private endpoint for the backend
   optional.
7. Diagnostic settings → Log Analytics (StorageRead/Write/Delete).
8. A real Azure integration test against a non-production account
   (upload with the SAS, completion, signed read, expiry, `sp=c` overwrite
   refusal, shared-key refusal).
9. Scheduling of `cleanup_raw_uploads` and `integrity_check` (Container Apps Jobs).

## 6. Production blockers

- No storage account, container, identity or role assignment exists.
- No real Azure integration test has run.
- Raw cleanup and integrity check are not scheduled.
- Phase 2.5F: startup must refuse production without real evidence storage,
  and `EVIDENCE_STORAGE_REQUIRED` must be switched on.
- Worker App upload flow is not implemented (Flutter unchanged).
- Retention cleanup and legal-hold APIs are not built (deliberately).
- Deployment artefacts (Dockerfile, IaC, CI) do not exist in the repository.
