# ECOHOMELY — local completion pass: readiness, open decisions, blockers

Scope: Backend, Worker App, Customer App, Management App, as of the local
completion pass after Phase 2.5E. **ECOHOMELY is not production-ready**: the
real provider integrations (Azure storage, Firebase, Entra) and device
validations below have not been run.

## 1. What this pass changed (summary)

| Repository | Change | Why |
| --- | --- | --- |
| Worker | With a backend, earnings show "not available" (no mock ₹ amounts recorded or displayed); `NoBackendEarningsPolicy`; error state instead of an endless spinner on a failed earnings read | No backend earnings ledger exists (D8/U8); remote builds displayed invented amounts |
| Worker | With a backend, no sample dashboard alerts | Hard-coded fake alerts ("job moved to 4 PM", "ID expiring") were shown to real workers |
| Worker | With a backend, the mock Communication section (synthetic customer phone, call/message log) is not offered | No backend communication API; actions did nothing real |
| Worker | With a backend, incident/safety reporting and scope-change requests show "not connected — contact Operations directly" | No backend API: reports stayed on the phone while appearing escalated |
| Worker | Real device GPS (`DeviceLocationService`, `geolocator`) for the arrival check with a backend; when-in-use location permission (Android/iOS) | Remote builds sent a hard-coded Koramangala position to the backend's distance check |
| Worker, Customer | `INTERNET` permission declared in the main Android manifest | Release builds relied on a plugin manifest merge |
| Management | Quality Reviewers view stored evidence photos on demand (signed, audited, short-lived link; inline, no referrer); placeholders labelled "not valid evidence" | The backend has served reviewer photo reads since Phase 2.5B; the UI still said "photo storage not available" |
| Management | Dockerfile: `VITE_*` as build args (defaults: Entra on, dev sign-in off), `.dockerignore` excludes `.env*`/`.git`/tests, runs as `node` | A local `.env` (possibly with dev sign-in) was baked into images; root user |
| Backend | Opt-in `CORS_ALLOWED_ORIGINS` (exact origins, never `*`, no credentials, https in production) | A deployed Management App on its own origin could not call the API |

### 1a. Second local pass (audit of incidents, scope changes, location, reviewer evidence, earnings, retention)

| Repository | Change | Why |
| --- | --- | --- |
| Worker | Arrival check shows the location source's own message (services off, permission refused, "allow it in Settings", no fix in time) and a distinct "not precise enough" message; any unexpected platform error becomes a refusal | Workers saw only "couldn't verify your location" (no way to fix a permanent denial); an unclassified plugin exception escaped and left "Mark Arrived" spinning |
| Worker | Mock-mode earnings amounts carry "Sample amounts for demonstration — not real earnings or payouts" | Mock amounts were unlabelled (with a backend the app already shows "not available") |
| Worker | The job-details incident notice is hidden when incidents are not offered | Defensive: device-only incidents never reach Operations |
| Worker | Device checklist rows 20–26 (GPS arrival: prompt, denial, permanent denial, services off, no fix, too far, double tap) | Real GPS behaviour is only covered by fakes |
| Management | The Quality Reviewer sees a follow-up's re-clean history (D22): each earlier job's review outcome and reason, issues and evidence; its photos open under that earlier job; "Re-clean of" on the job; empty checklist/evidence states; "Loading photo…" | The backend served `re_clean_history` since Phase 2.4C; the app ignored it |
| Backend + Management | Contract fixtures `quality.queue`, `quality.packet`, `quality.evidence_access` (recorded from the real routes), parsed by the Management App's real functions and type-checked | The reviewer API had no cross-repository contract coverage |
| Backend | `ops integrity-check --after-id` (resume; the report gives `last_checked_id`); `--limit` 1–10 000 and `cleanup-raw --batch` 1–1 000 enforced while parsing | Negative/huge values reached SQL `LIMIT`; a large store could not be checked in bounded runs |
| Backend | Test: the reviewer opens re-clean history photos only under the earlier job (404 through the follow-up), each read audited | D22 access path was untested |
| Backend | `alembic/env.py`: `fileConfig(..., disable_existing_loggers=False)` | An in-process migration (tests) silently disabled the `app.main` logger, failing the production-readiness warning tests depending on test order |

Verified unchanged (no change needed): incident and scope-change screens are gated with a backend ("not connected — contact Operations directly", every entry point); no backend incident/scope route exists; Quality Reviewer and Operations evidence routes stay distinct (each 403 for the other role), cross-job evidence is 404, issued reads are audited; no issue-close or follow-up-withdraw route exists (B, C); retention only reports blockers and nothing deletes verified evidence; `RE_CLEAN_WORKFLOW_ENABLED` and `EVIDENCE_STORAGE_REQUIRED` default off. (Phase 2.6 later added audit rows for refused signed reads — see §1b.)

### 1b. Phase 2.6 (backend workflow completion) — details in `docs/phase2_6_backend_workflow_completion.md`

| Change | Why |
| --- | --- |
| Refused signed reads to an authenticated principal of the route's role are audited (`signed_read_denied`: reason + status, on the path's job only, committed independently of the failed request); unknown jobs and missing role grants are logged (`app.evidence.access`, `app.auth.access`). Responses unchanged. Migration `0019_access_denials_maint_locks` | Refusals left no trace |
| `ops cleanup-raw`: database lease (`maintenance_locks`) — a second run exits 3 and touches nothing; `--max-minutes` time budget; `more_due`; JSON report with run id/start/end/status | Overlapping destructive runs were possible; runs were not bounded in time or observable |
| `integrity-check` report: start/end/status/`more_due` | Observability |
| Proposed Container Apps Job settings (not created) | Scheduling needs approval and staging |
| Worker release-build mock-data options (A refuse / B explicit labelled demo / C keep) with a ready implementation: `ecohomely_worker/docs/release_build_mock_data_proposal.md` (not applied) | Decision I |

### 1c. Phase 2.7 (release safety and maintenance readiness)

| Change | Why |
| --- | --- |
| Worker: a release build on mock data is refused unless `ECOHOMELY_DEMO_BUILD=true`; a demo build shows a permanent DEMO · MOCK DATA banner on every screen (`MaterialApp.builder`); the demo flag with `remote` is refused; an unknown `ECOHOMELY_DATA_SOURCE` is refused instead of silently meaning mock (`ecohomely_worker/docs/release_build_mock_data_proposal.md`) | Decision I: release builds must not silently use mock data |
| Worker + Customer Android: release signing from a git-ignored `android/key.properties` (`storeFile` relative to `android/`); an incomplete file fails the build; without it the debug key is used with a Gradle warning (shown with `-v` / Gradle; the Flutter tool hides it) | Prepares owner-key signing without any key in the repository |
| Worker iOS bundle id `com.example.ecohomelyWorker` → `com.ecohomely.ecohomelyWorker` (the Customer App's `com.ecohomely.*` convention; no iOS Firebase app or team referenced the old id) | Template placeholder in a shipping identifier |
| Backend: `APP_ENV=production` refuses a non-loopback `DATABASE_URL` without `sslmode=require`/`verify-ca`/`verify-full` (the URL is never echoed) | Phase 2.5E listed "DB TLS not enforced by the app" |
| Backend Dockerfile `HEALTHCHECK` on `GET /health` (stdlib only) | No container health check |
| Backend settings: `hide_input_in_errors=True` | **Defect**: a refused configuration's validation error (logged at startup) could print the full `DATABASE_URL` including the password |
| Maintenance operational design: `docs/phase2_7_maintenance_operations.md` | Scheduling, failure handling, alerting, coverage (design only) |
| More evidence-access security tests: both-grant / inactive staff, cross-job via the worker's own job, read-only short-lived links, no leakage in responses/logs/audit details, no delete/overwrite route | Strengthened verification (no defect found) |

### 1d. Phase 2.7.1 (regression verification and release safety)

| Change | Why |
| --- | --- |
| Customer App: same release rule as the Worker App — release + mock data refused unless `ECOHOMELY_DEMO_BUILD=true`; a permanent DEMO · MOCK DATA banner on every screen in demo builds; demo + `remote` refused; unknown `ECOHOMELY_DATA_SOURCE` refused. Debug/profile and backend builds unchanged | Release builds silently ran on mock data |
| Backend: resumable integrity check `ops integrity-check --resume` (`maintenance_cursors`, migration `0020_maintenance_cursors`, lease `evidence-integrity-check`); the cursor only ever passes compared objects | Scheduled runs re-checked the same first objects (§6a of `phase2_7_maintenance_operations.md`) |
| Verified locally in the built image: health check healthy; production refuses a non-TLS database URL without printing the password; a TLS URL is accepted | Task 4 |

## 2. Business decisions still required (not implemented — not guessed)

| # | Decision | Evidence | Blocks |
| --- | --- | --- | --- |
| A | **Worker earnings ledger** (U8/D8): amounts, commissions, deductions, payout timing, treatment of re-cleans. Phase 2.8A: the 11 exact questions, the proposed ledger design and draft API are in `docs/phase2_8a_worker_earnings_ledger_proposal.md` §5 | `docs/phase2_4b_reclean_business_rules.md` §8, D8 "Conflicts with the current state"; no backend earnings code | Showing any earnings to workers |
| B | **Issue closure without a re-clean** (U5/D19): which role (Operations, Quality Reviewer, both); allowed while a follow-up is in progress? | §4.4, §12.2 U5; close route deliberately not built | Resolving legacy/no-customer jobs (D21), issues Operations decide not to re-clean |
| C | **Follow-up withdrawal** (U5): who may withdraw a mistaken, not-yet-dispatched follow-up, given no cancel status exists | §12.2 U5 | Correcting a mistaken re-clean |
| D | **U4/U6/U7 wording/count details** if the client implementations need revisiting | §12.2 | — (clients implemented an interpretation) |
| E | **Incident / safety reporting and scope changes with a backend**: Phase 2.8C implemented the approved incident MVP (`docs/phase2_8c_incident_management_mvp.md`); still open: I-5 resolution/cancellation statuses, I-2/I-3 real alerting and a Safety role, I-7 incident evidence, the real Operations contact number, and scope-change follow-ups beyond the Phase 2.8D MVP (`docs/phase2_8d_scope_change_mvp.md` §5: customer approval, any effect on the job, withdrawal, evidence/notes). Original text: backend APIs (or an interim channel, e.g. an Operations phone line shown in the app). Needed before building: who receives a report (Operations, a safety role) and how fast for `critical`/`high` (alerting, not just a list); who may move an incident past `reported` and the allowed transitions; whether an incident pauses the job (no `INCIDENT_HOLD` status exists); for scope changes, who approves (customer, Operations, both), whether approval changes duration/schedule, and any price effect (the Worker contract exchanges no pricing) Phase 2.8B: 13 exact decisions (I-1…I-7, S-1…S-6) with options, API/DB impact and tests in `docs/phase2_8b_incident_scope_change_decisions.md` | No backend API exists; the Worker App's model only fixes the worker side (create → `reported`, append-only notes); gated in the Worker App | Field safety reporting in production; an intake without an owned response path would look escalated while nobody is alerted |
| F | **Customer–worker communication** (contact, calls, messages, notes): backend API and privacy rules | No backend API | Worker contacting customers in-app |
| G | **Evidence retention deletion**: authorization (who may delete), the deletion job, legal-hold APIs (place/release roles) | Approved: 180 days from resolution, holds/open items block; `retention.py` reports blockers only | Any evidence deletion (none exists) |
| H | Soft-delete retention for deleted RAW uploads (may contain GPS) — 14 days proposed | Phase 2.5E doc | Storage provisioning |
| I | ~~Release builds in mock mode~~ **Resolved for both apps** (Worker: Phase 2.7; Customer: Phase 2.7.1 — explicit `ECOHOMELY_DEMO_BUILD=true`, permanent banner). Still open: whether **profile** builds count as release builds (today: like debug, mock data allowed without a banner) | `ecohomely_worker/docs/release_build_mock_data_proposal.md` | Distributing profile builds |
| J | **Maintenance scheduling**: approve the cadence (proposed hourly `cleanup-raw`, daily `integrity-check`), where non-zero exit codes alert, and how much of the store `integrity-check` must cover per day | `docs/phase2_6_backend_workflow_completion.md` §2 | Creating the Container Apps Jobs |
| K | **Launcher/display names**: Android labels are still the package names (`ecohomely_worker`, `ecohomely_customer`); iOS shows the Flutter template's `Ecohomely Worker` / `Ecohomely Customer`, while the apps call themselves `ECOHOMELY Worker` / `ECOHOMELY`. Which names (and casing) ship? | Manifests, `Info.plist`, `MaterialApp.title` | Store listings |

## 3. Cloud-dependent blockers (preparation done; nothing provisioned)

- Azure: storage account, containers, lifecycle policy, managed identity + roles, diagnostics (`deploy/azure/provision_evidence_staging.sh`, dry-run only); live test `tests/test_azure_evidence_live.py` not run.
- Staging app tier: Container Registry, PostgreSQL Flexible Server (`sslmode=require`), Container Apps (API image built locally only), Management App hosting (image built locally only).
- Firebase staging project (customer + worker phone auth), Entra tenant + API app registration + SPA registration.
- Real-device runs: `ecohomely_worker/docs/phase2_5e_device_test_checklist.md` (camera, uploads, GPS arrival, permissions).

## 4. Authentication and release-readiness blockers

- Android release signing: `android/key.properties` support is in place (Phase 2.7); the owner's upload keystore is still needed (never committed). Until then release builds are debug-signed (verified: `apksigner` shows `CN=Android Debug`).
- iOS: signing team and provisioning for both apps (bundle ids now `com.ecohomely.ecohomelyWorker` / `com.ecohomely.ecohomelyCustomer`; iOS Firebase apps not registered).
- App display names: decision K.
- Firebase options per build (`--dart-define`), Entra SPA settings for the Management build.
- `flutter doctor`: Android licence status "unknown" on this machine (not accepted by Claude); a local Worker release APK nevertheless built in Phase 2.7 (demo build, debug-signed) after Gradle installed SDK Platform 35 under an already-present licence file.
- No CI/CD exists (no remotes or pipeline configuration in any repository).
- `EVIDENCE_STORAGE_REQUIRED` and production startup refusal (Phase 2.5F): the refusal is built (Phase 2.9A, `docs/phase2_9a_production_safety_hardening.md`); enabling the setting still awaits real storage and owner approval.

## 5. Remaining tasks (priority order)

1. Owner decisions A–C and E (above); then build the issue-close/withdraw routes (U5) and incident/scope backend APIs as decided.
2. Approve and provision non-production Azure storage; run the live Azure test and `azure-smoke` (Phase 2.5E procedure).
3. Staging app tier + Firebase/Entra staging configuration; deploy API and Management images.
4. Device runs (camera, uploads, GPS arrival, permissions, restart recovery) on Android and iOS.
5. Release signing (Android keystore, iOS signing) and CI/CD.
6. Phase 2.5F: mandatory real evidence in production.
7. Earnings ledger (after decision A), then connect the Worker App's earnings screens.
8. Schedule `cleanup-raw` / `integrity-check` (entry points, lease and proposed settings ready — Phase 2.6); retention deletion workflow (after decision G).
