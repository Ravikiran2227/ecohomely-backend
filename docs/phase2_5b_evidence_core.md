# Phase 2.5B — Evidence storage core (provider-neutral)

> Updated by Phase 2.5C (`docs/phase2_5c_azure_evidence_storage.md`): the
> Azure Blob adapter exists, the raw object is deleted only after the
> verified state is committed, and rejected/expired raw objects are kept in
> quarantine until the raw cleanup removes them.

Status: implemented behind a storage **port**; no provider adapter exists.
Production evidence upload does **not** work yet: it needs the Azure Blob
adapter (Phase 2.5C) and is made mandatory only in Phase 2.5F.

## Approved decisions and where they live

| Decision | Implementation |
| --- | --- |
| U1 upload | `app/evidence/service.py`: intent → short-lived signed PUT to the private holding area `incoming/{job}/{upload}` → `complete`: the server reads, validates, re-encodes, hashes and writes `evidence/{job}/{upload}.jpg`, then confirms it exists with the right size. Only then `verified`. |
| U2 verification | `app/evidence/verifier.py` `PersistedEvidenceVerifier`: the DB link and `verified` status are necessary but never sufficient — the object is re-read and its size and SHA-256 compared every time. Storage unreachable → 503, nothing written (fail closed). |
| U2 daily integrity check | `integrity_check()` — design + read-only implementation, **not scheduled** (see below). |
| U3 duplicates | SHA-256 of the processed JPEG (and of the uploaded bytes): an identical photo already verified for the same job is `rejected` / `duplicate_content`. Enforced also by the partial unique index `uq_evidence_uploads_job_id_sha256` (verified rows). Other jobs are unaffected. |
| U6 eligibility | Only the assigned worker, only in `scope_confirmed`, `in_progress`, `checklist_completed` (409 `job_not_accepting_evidence` otherwise). No status added or changed. |
| U10 formats | `app/evidence/processing.py` (Pillow): JPEG/PNG by signature **and** full decode; declared type must match; HEIC/HEIF, other formats, corrupted/truncated, animated, < 320 px short edge, > 12 MP (M10/R1; was 40 MP — checked from the file header before Pillow opens it), more than 64 KB of metadata in total (M10/R1), oversized bytes → rejected. Orientation applied, then pixels only (EXIF/GPS, XMP, IPTC, ICC, comments dropped), stored as baseline RGB JPEG q85. |
| Startup guard (Option A) | `app/core/config.py` + `app/main.py`: production refuses a non-real storage and refuses `EVIDENCE_STORAGE_REQUIRED` while the provider is `none`; it logs the unmet production-enablement requirements (`production_evidence_readiness`) but does not refuse to start — that becomes a refusal in Phase 2.5F. |
| `mock://` | `app/reclean/evidence.py`: a placeholder never passes the quality-pass gate, whatever verifier, storage or setting is configured. A linked item's reference must be `evidence:<upload id>` (DB CHECK), so a placeholder can never be linked to an upload. |
| Legal holds | Schema only (`evidence_legal_holds`). No API, no cleanup job, no evidence deletion. |

## Settings (all safe by default)

| Setting | Default | Notes |
| --- | --- | --- |
| `EVIDENCE_STORAGE_PROVIDER` | `none` | The only accepted value until 2.5C. No fake/in-memory provider exists in `app/`. |
| `EVIDENCE_STORAGE_REQUIRED` | `false` | U7. On: submission accepts only verified uploads (422 `placeholder_evidence_not_accepted`) and every job's quality pass needs verifiable evidence. Refused in production while the provider is `none`. |
| `RE_CLEAN_WORKFLOW_ENABLED` | `false` | Unchanged; production still refuses it without a verifier of real evidence. |
| `EVIDENCE_UPLOAD_MAX_BYTES` | 10 MiB | ≤ 25 MiB. |
| `EVIDENCE_UPLOAD_URL_TTL_SECONDS` | 600 | 60–900. |
| `EVIDENCE_PENDING_UPLOAD_TTL_SECONDS` | 3600 | Pending uploads then expire. |
| `EVIDENCE_READ_URL_TTL_SECONDS` | 300 | 60–900. |
| `EVIDENCE_MAX_UPLOADS_PER_JOB` | 50 | Pending + verified. |

With provider `none` every evidence upload/read route answers 503
`evidence_storage_unavailable`; legacy submission is unchanged.

## API

Worker: `POST …/worker/jobs/{job}/evidence/uploads` (intent),
`POST …/uploads/{upload}/complete`, `GET …/uploads`,
`POST …/evidence/{evidence}/access` (signed read of own job). Submission is
the existing `POST …/worker/jobs/{job}/evidence`, whose items may now carry
`upload_id` instead of `reference`.

Quality reviewer: `POST …/quality/jobs/{job}/evidence/{evidence}/access`
(jobs with a review only). Operations: `POST …/operations/jobs/{job}/evidence/{evidence}/access`.
There is no customer route. Every signed read and upload outcome is written
to `evidence_access_log` (not `job_events`). No response contains a storage
key; signed URLs appear only in the response that issues them and are never
logged or persisted.

## Migration 0017 (`0017_evidence_storage`, after 0016)

Additive: `evidence_uploads`, `evidence_access_log`, `evidence_legal_holds`,
and nullable `job_evidence.evidence_upload_id` (unique, FK RESTRICT, CHECK
`reference = 'evidence:' || evidence_upload_id`). Existing rows are not
backfilled or rewritten. Downgrade is refused (changing nothing) while any
upload, audit row, legal hold or linked evidence exists; offline downgrade
is refused.

## Daily integrity check (design)

`app.evidence.verifier.integrity_check(db, storage, limit=1000, after_id=None)`:

- re-reads every `verified`, non-deleted upload in id order, in resumable
  batches (`after_id`), and compares size + SHA-256 with the stored record;
- **read-only**: changes no status and deletes nothing; mismatches are
  reported for Operations to investigate. Such evidence already cannot pass
  review, because the verifier performs the same comparison;
- stops at the first storage outage and reports `storage_unavailable` —
  nothing is assumed intact.

Not scheduled in 2.5B. To be wired with the provider (2.5C+): a daily job
under a system identity, a metric/alert on mismatches and outages, and a
report destination. It must never delete or "repair" evidence.

## Remaining Azure-specific work (Phase 2.5C+)

- Azure Blob adapter implementing `EvidenceStorage` (`is_real = True`):
  user-delegation SAS bound to one blob, method, content type and short
  expiry; managed identity; private container, no public access; `read`
  with a byte cap; `head`; idempotent `delete`.
- A lifecycle rule removing stale `incoming/` blobs (abandoned or failed
  uploads), since the server's own cleanup of `incoming/` is best effort.
- Provider-side size limits where the SAS cannot bind `max_bytes` (the
  server re-checks at completion regardless).
- Scheduling and alerting for the integrity check.
- Retention, legal-hold APIs and the deletion workflow (uses the reserved
  `deleting` / `deleted` statuses) — after review.
- Phase 2.5F (built in Phase 2.9A): turn `production_evidence_readiness` into a startup refusal
  and switch `EVIDENCE_STORAGE_REQUIRED` on in production.

## Known limitations

- Nothing works end to end in any deployed environment until an adapter exists.
- After verification or rejection the server deletes the unvalidated
  `incoming/` object (it may contain GPS/EXIF). This is the holding area,
  not evidence; verified evidence is never deleted.
- The client's PUT is not size-bound by every provider; the server reads at
  most `max_bytes + 1` and rejects larger uploads.
- Image processing is synchronous within `complete` (≤ 12 MP since M10/R1,
  ≤ 25 MiB), at most 2 decodes at a time per API process; a request that
  waits more than 5 s for a decode slot gets 503 `evidence_processing_busy`
  (no attempt counted). See `docs/m10_r1_pillow_remediation.md`.
