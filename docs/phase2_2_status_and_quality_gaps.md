# Phase 2.2 — Sign-in status and quality workflow gap review

Documentation only. Nothing here changes behaviour; every "change" listed in
section 4 is a proposal awaiting approval.

## 1. Configuration status

Legend: **A** = already configured, **B** = missing external setup,
**C** = implemented but not tested against the real provider.

### Firebase (worker phone OTP)

| Item | Status | Notes |
|---|---|---|
| Firebase project `ecohomely-dev` exists | A | Shared with the Customer App. |
| Phone sign-in provider enabled | A | Read-only check of the Identity Toolkit config. One test phone number is configured (not listed here). |
| Customer Android app registered, debug SHA-1/SHA-256 registered | A | Matches `~/.android/debug.keystore`. |
| Worker Android app registered in Firebase | **B** | Not registered. Phase 2.3A changed the worker `applicationId` from the template value `com.example.ecohomely_worker` to `com.ecohomely.ecohomely_worker`; register that id. |
| Worker SHA-1/SHA-256 registered | **B** | Needed for Play Integrity / reCAPTCHA app verification on Android. |
| Worker Firebase options (`ECOHOMELY_FIREBASE_API_KEY/APP_ID/PROJECT_ID/MESSAGING_SENDER_ID`) | **B** | Supplied as dart-defines only; no `google-services.json` or `firebase_options.dart` is committed. Values come from the worker app registration above. |
| Release signing key | **B** | Both apps sign release builds with the debug key. A real upload key (and its SHA fingerprints in Firebase) is needed before distribution. |
| Backend `WORKER_AUTH_PROVIDER=firebase`, `WORKER_FIREBASE_PROJECT_ID` | **B** | Not set in the local `.env` (dev auth in use). |
| Worker App OTP flow (send, verify, resend, change number, session expiry, 401 refresh-once, `worker_not_linked`) | **C** | Covered by fake-gateway tests only. |
| Backend Firebase ID-token verification for workers | **C** | Covered with locally signed test tokens only. |
| Operations UID linking (`/operations/workers/{id}/identity`, Sign-in Links page) | **C** | Backend and admin tests only; no real Firebase UID has been linked. |
| Android `INTERNET` permission in release | A | Not in the main manifest, but contributed by the `firebase-auth` library and merged into release builds. |

### Microsoft Entra ID (management staff)

| Item | Status | Notes |
|---|---|---|
| Tenant, API app registration, exposed scope, SPA app registration, redirect URIs | **B** | Nothing exists locally (no tenant/client/audience values, no Azure CLI profile). Nothing was invented. |
| Backend `STAFF_AUTH_PROVIDER=entra`, `ENTRA_TENANT_ID`, `ENTRA_API_AUDIENCE`, `ENTRA_REQUIRED_SCOPE` | **B** | Unset; staff realm uses dev auth. |
| Admin `VITE_STAFF_AUTH=entra`, `VITE_ENTRA_TENANT_ID/CLIENT_ID/API_SCOPE/REDIRECT_URI` | **B** | Unset; admin uses dev sign-in. |
| Staff records and role grants (`python -m app.staff.cli`) | **B** | Each real staff member must be created and granted `operations` and/or `quality_reviewer` against their Entra `oid`. |
| Backend Entra access-token verification (RS256, issuer, tid, audience, exp/nbf/iat, v2.0, oid, `scp`) | **C** | Tested with locally generated keys/JWKS only. |
| Admin MSAL flow (redirect sign-in, silent token, `/staff/me` roles, sign-out) | **C** | Tested with a fake MSAL client only; the Entra-mode build succeeds with placeholder values. |

## 2. External setup required (by the project owner)

Firebase (worker):
1. ~~Decide the final Android `applicationId`~~ — done in Phase 2.3A: `com.ecohomely.ecohomely_worker`. See `phase2_3a_real_sign_in_setup.md` for the full setup.
2. Register that Android app in project `ecohomely-dev` (or a dedicated worker project) and add the debug and release SHA-1/SHA-256 fingerprints.
3. Pass the registration's API key, app id, project id and sender id as dart-defines with `ECOHOMELY_AUTH=firebase` and remote mode.
4. Set `WORKER_AUTH_PROVIDER=firebase` and `WORKER_FIREBASE_PROJECT_ID` on the backend.
5. For each worker: they sign in once, Operations confirm the person and link the Firebase UID on **Workforce → Sign-in Links**.
6. Optionally add a Firebase test phone number for a repeatable real-provider test (no SMS is sent).

Entra (staff):
1. Register an API application (v2.0 access tokens), expose a delegated scope (for example `access_as_user`); its application (client) id is the audience. Full detail: `phase2_3a_real_sign_in_setup.md`.
2. Register a SPA application with the admin redirect URI(s), grant it the API scope, and grant admin consent.
3. Set backend `STAFF_AUTH_PROVIDER=entra`, `ENTRA_TENANT_ID`, `ENTRA_API_AUDIENCE`, `ENTRA_REQUIRED_SCOPE`.
4. Set admin `VITE_STAFF_AUTH=entra` and the four `VITE_ENTRA_*` values; rebuild.
5. Create staff members and role grants with the staff CLI using each person's `oid`.

## 3. Real sign-in tests

None have been run. Real phone OTP and real Entra sign-in are **not** shown to
work. Suggested first real tests once section 2 is done:

- Worker: Firebase test phone number → OTP screen → code → backend 403 `worker_not_linked` → Operations link UID → sign in again → job list loads.
- Staff: Entra sign-in with an `operations` grant → `/staff/me` → Sign-in Links page; with only `quality_reviewer` → Quality Reviews page and 403 on operations routes.

## 4. Quality workflow gap review

### 4.1 What happens after a quality failure
`POST /quality/jobs/{id}/review` with a fail moves the job
`QUALITY_REVIEW → RE_CLEAN_REQUIRED` (`app/jobs/completion.py`), creates an OPEN
quality issue of type `re_clean_required` with the reason, and records a
`quality_failed` event attributed to the reviewer's staff id. The customer
sees the job as "processing" (`app/customers/projection.py`).

**Gap:** `RE_CLEAN_REQUIRED` is terminal in practice. No transition in
`app/jobs/transitions.py` leaves it, so the job and its OPEN issue stay there
indefinitely. Nothing notifies Operations other than the queue/issue data.

### 4.2 Can Operations re-dispatch a re-clean through existing routes?
**No.** Dispatch only creates `OFFERED` from `READY_FOR_DISPATCH`; pre-assignment
and release paths also start from `READY_FOR_DISPATCH`/`VALIDATED`. No existing
route moves a job from `RE_CLEAN_REQUIRED` back into dispatch, and no route
creates a follow-up job for the re-clean.

### 4.3 Can the same worker be selected again?
- Dispatch excludes workers with a **rejected or expired** offer for the same
  job (`previously_offered`, `_CLOSED_UNACCEPTED` in `app/dispatch/service.py`).
  The worker who **accepted** and did the job is *not* excluded by that rule.
- So if the same job were re-dispatched, the original worker would be
  eligible; if a new follow-up job were created, every worker would be
  eligible. Whether the original worker *should* do the re-clean is a business
  rule that has not been decided, and no rule was added.
- `RE_CLEAN_REQUIRED` is not counted as open workload, so the original worker's
  capacity is already freed.

### 4.4 Evidence storage
`job_evidence` (`app/jobs/completion_models.py`) stores `evidence_type`,
`reference` (string ≤ 500), `captured_at`, `note`, `worker_id`. `reference` is a
free-form placeholder; the API documents it as `mock://…`. There is no object
storage, no upload endpoint, no content type/size/hash, and no access control
on the referenced object (there is no object).

### 4.5 Real upload versus placeholders
All evidence is placeholder. The Worker App has no camera/gallery/file
dependency; job, incident and scope-change evidence create `mock://…`
references on the device and submit those strings. The quality packet and the
customer completion view pass the references through unchanged and never
build a URL. No photo exists for a reviewer to look at.

### 4.6 Quality Reviewer access
- Only staff with the `quality_reviewer` grant can use `/quality/...`; roles in
  the Entra token are ignored, grants come from `staff_role_grants`.
- The queue lists jobs whose review is PENDING (`QUALITY_REVIEW`). The packet
  is readable for any job under or past quality review (other jobs are 404)
  and is redacted: no customer name, id, address, coordinates or free-text
  instructions; event metadata other than a decision reason is dropped.
- Any reviewer can read and review any such job: there is no assignment,
  claim or conflict-of-interest rule (deliberately not added).
- Reviewers can read `RE_CLEAN_REQUIRED` jobs but cannot act on them; nobody
  can (4.1).

### 4.7 Minimum changes for private evidence storage (proposal, not implemented)
No provider is chosen here. Provider-neutral minimum:
1. **Storage port** in the backend (`put` via pre-signed upload, `signed_read_url`, `delete`) with one adapter chosen later; private bucket/container, no public access.
2. **Upload intent endpoint** for the assigned worker only: `POST /worker/jobs/{id}/evidence/uploads` returns an object key under `jobs/{job_id}/evidence/{uuid}` and a short-lived pre-signed PUT limited by content type and size.
3. **Evidence row changes** (migration): `storage_key`, `content_type`, `size_bytes`, `sha256`, `upload_status` (`pending|stored|rejected`); keep `reference` for existing placeholders.
4. **Submission check**: evidence submission accepts only keys the backend issued for that job and worker and that are confirmed stored.
5. **Read access**: short-lived signed read URLs issued per request to the assigned worker, a quality reviewer for a job under review, and Operations; never to other workers; customer access to be decided.
6. **Retention and deletion** policy, audit events for upload and read, and EXIF/location stripping on the device or server.
7. **Worker App**: a capture/pick dependency and an upload queue that survives offline use.

Each of these is a design decision for approval; re-clean behaviour (4.1–4.3)
is a separate decision and is not covered by this list.

## 5. Security limitations (current)
- No real-provider test of Firebase or Entra exists; correctness rests on unit tests with locally signed tokens.
- Release builds of both Flutter apps are signed with the debug key.
- The Worker App package id is a template placeholder.
- Firebase web API keys are passed as build-time defines; they are not secrets but should be restricted (Android app + SHA) in Google Cloud once the app is registered.
- Development auth remains enabled in the local `.env`; `create_app` refuses dev providers only when `APP_ENV=production`.
- Evidence references are unauthenticated placeholder strings.
