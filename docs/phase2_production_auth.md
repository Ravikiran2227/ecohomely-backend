# Phase 2 — Production authentication and role-based authorization

| Principal | Identity | Backend mapping | Routes |
|---|---|---|---|
| Customer | Firebase ID token: Phone sign-in, or (R1 identity) an ECOHOMELY custom token with `eh_role=customer` | `customers.auth_subject` = UID | `/api/v1/customer/...` |
| Worker | Firebase ID token (`WORKER_FIREBASE_PROJECT_ID`): Phone sign-in, or (R1 identity) a custom token with `eh_role=partner` | `workers.auth_subject` = UID, **linked by Operations** | `/api/v1/worker/...` |
| Operations | Microsoft Entra ID v2.0 access token | `staff_members` (tenant, object id) + grant `operations` | `/api/v1/operations/...` |
| Quality Reviewer | Microsoft Entra ID v2.0 access token | `staff_members` + grant `quality_reviewer` | `/api/v1/quality/...` |

**R1 identity (build step 2, 17 Nov 2026; design `00_PROJECT_DOCUMENTATION/R1_IDENTITY_DESIGN.md` §7,
review `00_PROJECT_DOCUMENTATION/R1_IDENTITY_05_REVIEW.md`).** Which Firebase sign-in kinds are
accepted is `FIREBASE_ACCEPTED_SIGNIN_KINDS` for the Customer API and (R1-FU1)
`WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS` for the Worker API (`phone`, `custom` or both; default
`phone`; production must state both, the worker one when `WORKER_AUTH_PROVIDER=firebase`).
A `custom` session is accepted only with `eh_v == 1`, the role the API serves (`customer` /
`partner`, checked in the verifier), an E.164 `eh_phone` and a positive numeric `eh_pv_at` at most
60 s in the future (R1-FU1 clock skew, `CLAIM_CLOCK_SKEW_SECONDS`); only the `eh_*` claims are trusted. Sensitive routes (payments, the refunding customer
cancellation, the customer extra-work decision, applicant KYC / bank documents) also check session revocation
(`FIREBASE_CHECK_REVOKED=true`, required in production; Application Default Credentials with
Firebase Authentication read access; fails closed with 503).

## Rules

- **Workers.** The worker id comes from the database row linked to the
  verified UID — never from a token claim, header, path or body. An unlinked
  UID is `403 {"reason": "worker_not_linked"}`. Links are created only by
  Operations (`PUT /api/v1/operations/workers/{worker_id}/identity` with
  `{"firebase_uid": ...}`), are unique both ways, and are never derived from a
  phone number. Unlink with `DELETE` on the same path. Existing ownership,
  eligibility, availability, capacity, territory and schedule checks are
  unchanged.
- **Staff.** `app/auth/entra.py` verifies RS256 signature (tenant JWKS),
  issuer, `tid`, audience, `exp`/`nbf`/`iat`, `ver == 2.0`, `oid`, and the
  required delegated scope in `scp` (app-only tokens are refused). Roles in the
  token (`roles`, `groups`, `wids`) are ignored: authorization comes only from
  `staff_role_grants`. Operations and Quality Reviewer are independent grants.
  The actor recorded on job events is the staff id from the database.
- **Quality Reviewers** (Phase 2.1, `app/quality/router.py`) may read the review
  queue (`GET /api/v1/quality/jobs`) and the review packet of a job under or
  past quality review (`GET /api/v1/quality/jobs/{id}`: redacted job, checklist,
  evidence references, the customer's confirmation / reported issue, review,
  quality issues, redacted history), and decide
  (`POST /api/v1/quality/jobs/{id}/review`: pass → `completed`; fail, reason
  required → `re_clean_required` + OPEN quality issue). Any other job is 404.
  No customer name, id, address, coordinates or instructions are returned.
  They have no Operations route (dispatch, linking, qualifications, territories,
  capacity) and Operations have no Quality route unless granted both.
- **`GET /api/v1/staff/me`** reports the staff id and the backend's grants (the
  Management App uses it to choose what to show; every route still enforces).
- **Realms.** `/api/v1/dev/...` accepts only the unsigned dev principals and
  exists only with `ENABLE_DEV_AUTH=true` outside production. The production
  routes accept only verified staff tokens. A route outside both realms
  refuses. `create_app` refuses dev providers when `APP_ENV=production`.

## Production routes

The existing handlers, re-mounted (`app/api/production_routes.py`):

- `/api/v1/dev/operations/...` → `/api/v1/operations/...` (jobs, events,
  validate, territory, dispatch context, offers read/reject/expire,
  territories and coverage, worker skills / qualifications / capacity /
  schedule / exceptions / schedule impact / training assignment and
  assessment, worker identity link)
- `/api/v1/dev/dispatch/...` → `/api/v1/operations/dispatch/...`
- plus the production-native Quality API and `/api/v1/staff/me` (Phase 2.1)

Not re-mounted: `/dev/customer/jobs...` and `/dev/customer/jobs/{id}/confirmation`
(development simulators; production customers use `/api/v1/customer/...`).

## Configuration

```
WORKER_AUTH_PROVIDER=firebase
WORKER_FIREBASE_PROJECT_ID=<Firebase project id>
STAFF_AUTH_PROVIDER=entra
ENTRA_TENANT_ID=<Directory (tenant) id>
ENTRA_API_AUDIENCE=<API registration's Application (client) id>
ENTRA_REQUIRED_SCOPE=<bare delegated scope name, e.g. access_as_user>
```

How the verifier (`app/auth/entra.py`) uses them:

- `ENTRA_TENANT_ID` is compared exactly with the token's `tid`, and builds the
  expected issuer `https://login.microsoftonline.com/<tenant id>/v2.0` and the
  signing-key URL. Use the GUID as the portal shows it.
- `ENTRA_API_AUDIENCE` is compared exactly with `aud`. Only v2.0 access tokens
  are accepted (`ver == "2.0"`), and in those Entra sets `aud` to the API
  registration's **Application (client) id**. The Application ID URI
  (`api://...`) is not the audience and the two are not interchangeable.
- `ENTRA_REQUIRED_SCOPE` must appear as one whole value in the space-separated
  `scp` claim, which carries **bare** scope names (`access_as_user`). The full
  `<Application ID URI>/<scope>` string is what the Management App requests
  (`VITE_ENTRA_API_SCOPE`), not what the backend checks.

A provider selected without its values refuses to start. Unset providers leave
their routes unavailable (503) or unmounted. None of these values is a secret.

## Staff administration

```
python -m app.staff.cli grant --tenant <tid> --object-id <oid> --name "<name>" --role operations --by "<admin>"
python -m app.staff.cli grant --tenant <tid> --object-id <oid> --name "<name>" --role quality_reviewer --by "<admin>"
python -m app.staff.cli revoke --tenant <tid> --object-id <oid> --role operations
python -m app.staff.cli deactivate --tenant <tid> --object-id <oid>
python -m app.staff.cli list
```

## Migration

`0015_worker_and_staff_identity` (after `0014_job_package_fields`) adds the
worker link columns and the staff tables. Its downgrade refuses while links or
staff exist unless run with `-x discard_worker_and_staff_identity=true`.

## External setup still required

1. **Entra app registration(s)** in the organisation's tenant: an API
   registration issuing v2.0 access tokens (its client id → `ENTRA_API_AUDIENCE`)
   and exposing a delegated scope (its bare name → `ENTRA_REQUIRED_SCOPE`), and
   a SPA registration for the Management App with its redirect URI and
   permission to that scope. The Management App's Microsoft sign-in (MSAL) was
   implemented in Phase 2.1; full setup: `phase2_3a_real_sign_in_setup.md`.
2. **Worker Firebase app**: the Worker App's Android package id is
   `com.ecohomely.ecohomely_worker` (Phase 2.3A); register it in the Firebase
   project with its SHA-1/SHA-256 fingerprints (Phone sign-in is already
   enabled in `ecohomely-dev`). The Worker App's Firebase phone sign-in was
   implemented in Phase 2.1; full setup: `phase2_3a_real_sign_in_setup.md`.
3. Provision staff with the CLI and link each worker's Firebase UID.
