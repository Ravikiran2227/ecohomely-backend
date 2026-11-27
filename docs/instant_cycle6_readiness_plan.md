# Instant Cycle 6: staging readiness, audit and execution plan

Date: 2026-11-12. **Audit and planning only.** No code, test, migration, Dockerfile, template, dependency or
configuration was changed. Nothing was committed, pushed or deployed. Azure, Firebase and Razorpay were not accessed.
Cycle 6 implementation has **not** started.

Inputs:
- `docs/instant_cycle5_report.md` (audit, D1–D9)
- `docs/instant_cycle5_decision_implementation_report.md` (D1/D7/D9, closure §9)
- `docs/platform_readiness_and_open_decisions.md` (A–I)
- `docs/staging_runbook.md`
- `docs/cycle4_extra_work_payment_architecture.md`
- the four repositories as they stand today (read-only inspection)

**Summary.** The code base is locally verified and fail-closed. Staging is blocked by four things, none of which
engineering can resolve alone:
1. **Source control:** no remote and no CI run, and almost all work is uncommitted. This is the largest risk.
2. **External resources and credentials:** Azure, a Firebase staging project, FCM, APNs, Entra, Razorpay test mode,
   signing keys, a domain.
3. **Owner decisions:** D2–D6, D8, A–I, prices and GST, Bathroom Cleaning.
4. **A small set of independent engineering hardening items:** the worker release safeguards, request IDs, a staff
   revocation audit and the staging runbook.

Section 5 sequences the work so that the independent items can start as soon as the Owner approves them, without
waiting for the external resources.

---

## 1. Repository baseline (Task 1)

### 1.1 State of the four repositories

| | Backend | Customer (Flutter) | Worker (Flutter) | Admin (React Router) |
|---|---|---|---|---|
| Path | `instant/ecohomely_backend` | `instant/customer/ecohomely_customer` | `instant/worker/ecohomely_worker` | `dashbord/ecohomely-admin` |
| Branch | `main` | `main` | `main` | **`master`** |
| HEAD | `b369f1b` | `8269740` | `bf90711` | `72ee887` |
| Commits | 2 | 1 | 1 | 2 |
| Last commit | 2026-10-10 | 2026-10-10 | 2026-10-10 | 2026-10-10 |
| Remotes | **none** | **none** | **none** | **none** |
| Stashes | 0 | 0 | 0 | 0 |
| Uncommitted files | **563** (59 modified, 504 untracked) | **360** (63 modified, 297 untracked) | **294** (98 modified, 1 deleted, 195 untracked) | **221** (49 modified, 172 untracked) |
| Test files | 116 (`tests/**/test_*.py`, incl. the contract test) | 59 `*_test.dart` | 135 `*_test.dart` | 46 |
| Last verified result | 3251 tests: 3238 passed, 0 failed, 13 skipped (Cycle 5 final, PostgreSQL) | 992 passed, 7 skipped (Cycle 5 D1) | 1300 passed, 6 skipped (Cycle 5 D1) | 746 passed (**Cycle 4**; not rerun in Cycle 5, see 1.3) |
| CI workflow | `.github/workflows/ci.yml` (147 lines): Python 3.12.4 pin, `pip check`, constraints, offline migrations, config profiles, PG16 drift/downgrade/re-upgrade, full suite (SQLite + PostgreSQL), "no PG test skipped for lack of a DB", image build + smoke | `ci.yml` (104 lines): format, analyze, release-safety tests, full suite, dev debug APK, "release builds fail closed" | `ci.yml` (38 lines): analyze + tests only | `ci.yml` (46 lines): typecheck, tests, build, formatting (Node 24) |
| CI state | **untracked** (`?? .github/`); never run | untracked; never run | untracked; never run | untracked; never run |
| `.env` | present, git-ignored (keys only: `APP_ENV`, `DATABASE_URL`, `API_HOST`, `API_PORT`, `LOG_LEVEL`, `ENABLE_DEV_AUTH`, `CUSTOMER_AUTH_PROVIDER`, `FIREBASE_PROJECT_ID`); local development values | — | — | present, git-ignored (`VITE_API_ORIGIN`, `VITE_API_TIMEOUT_MS`, `VITE_ENABLE_DEV_AUTH`, `ECOHOMELY_BACKEND_URL`) |

Values in `.env` files were **not** read; only the key names were listed.

**Migration head:** `0026_instant_cycle4`, a single head. There are 26 revision files under `alembic/versions`. The
Cycle 5 final verification showed no drift, and the offline SQL check passed (1345 lines).

### 1.2 Environment and configuration readiness

**Backend**
- 16 feature flags, all off by default:
  - `enable_dev_auth`, `api_docs_enabled`, `bathroom_cleaning_customer_enabled`
  - `instant_pricing_enabled`, `instant_payments_enabled`, `instant_cancellation_enabled`, `instant_otp_enabled`
  - `instant_notifications_enabled`, `instant_extra_work_enabled`, `instant_auto_dispatch_enabled`
  - `instant_worker_onboarding_enabled`, `instant_operations_alerts_enabled`, `instant_worker_activation_enabled`
  - `instant_scheduler_enabled`, `instant_alert_acks_enabled`, `instant_alert_escalation_enabled`
- Production guards (`APP_ENV=production`) refuse:
  - pricing while any price is PROVISIONAL
  - payments without pricing, or with a provider other than Razorpay
  - escalation, outright (mock channel only)
  - notifications without `fcm`
  - OTP without a pepper
  - `http://` CORS origins
  - API docs
  - dev auth
  - a wildcard `FORWARDED_ALLOW_IPS`
- The staging-shaped profile passes `config_check`.

**Customer**
- Flavours `dev` / `staging` / `prod`, with ids `com.ecohomely.ecohomely_customer` / `com.ecohomely.customer.staging` / `com.ecohomely.customer`.
- Only the **dev** `android/app/google-services.json` exists (project `ecohomely-dev`, package `com.ecohomely.ecohomely_customer`).
- Release builds fail closed without `key.properties`. `-PallowDebugSigning` is an explicit local opt-out.
- Release and profile builds require an `https://` API URL.

**Worker**
- No flavours: one Android id, `com.ecohomely.ecohomely_worker`.
- Firebase options come from dart-defines.
- A release build **falls back to the debug key with a warning** when `key.properties` is missing (§4).
- No https-only API rule.

**Admin**
- MSAL 5.22.0 (Entra).
- The Dockerfile bakes `VITE_*` build args (Entra on, dev auth off by default) and excludes `.env*`.
- No staging app registration exists.

**Deployment assets (backend `deploy/azure/`)**
- `provision_evidence_staging.sh` (dry run by default)
- the scheduler and maintenance-job ARM templates and `README_scheduler.md` (D7). **ARM `what-if` has never been run.**

### 1.3 Inconsistencies with the Cycle 5 report and the Cycle 6 brief

| # | Finding | Effect | Proposed handling |
|---|---|---|---|
| 1 | The brief says "Customer, Worker and Admin verification passed". Cycle 5 changed nothing in Admin and did **not** rerun its suite; the last Admin result is Cycle 4 (746 passed). | The statement is accurate for Customer and Worker only. | Rerun the Admin typecheck, tests and build at the start of Cycle 6 (WS1). |
| 2 | Decision **I** (`platform_readiness_and_open_decisions.md`) says "still open: whether profile builds count as release builds". Both apps' code already treats profile builds as release builds (worker Phase 2.9F `releaseRulesApply`, customer M1 `release \|\| profile`). | The document is stale, or the code made a decision the Owner has not formally recorded. | The Owner confirms; then close decision I in the document (WS4). |
| 3 | The worker release build signs with the **debug key** when `key.properties` is missing (gradle warning only), while the customer build **refuses** (fail closed). Cycle 5 described the worker APK as "debug-signed; not distributable" but did not list the missing fail-closed guard as a gap. | A debug-signed worker APK can be produced and passed around by mistake. | New finding; WS2 (needs an Owner instruction). |
| 4 | The Admin default branch is `master`; the others use `main`. | Branch protection and CI triggers must name the right branch. | Owner choice when remotes are created (WS1). |
| 5 | Local Node is **v22.23.2**; the Admin CI and Dockerfile use **Node 24**. | The Admin suite was verified locally on a different major version than CI will use. | Run the Admin suite on Node 24 in CI or locally before staging (WS1). |
| 6 | The backend CI pins Python **3.12.4**; the pinned image runs **3.12.16** (a known smoke-test warning). | Tests and runtime differ by patch version. | Owner decides whether to move the CI pin (WS1 / WS10). |
| 7 | `staging_runbook.md` (last changed 2026-10-17) mentions **no** `INSTANT_*` flag, no FCM, no Razorpay, no OTP pepper, no scheduler or jobs. | The runbook cannot be followed for an Instant staging. | WS4. |
| 8 | The price book holds only the three **Bathroom** packages, all `provisional`. Bathroom Cleaning is disabled. | No bookable package has a final price, so production refuses pricing, and therefore payments. | Owner decisions in §2.8 and §2.9. |

No inconsistency was found in the migration head, the test counts, the D1 permission set, the D9 Dockerfile or the D7
templates. They match the Cycle 5 reports.

---

## 2. Outstanding Owner decisions (Task 2)

Engineering presents the facts and options only. **No decision below is taken on the Owner's behalf.** Where earlier
reports gave an engineering recommendation, it is quoted as such.

### 2.1 D2: customer and worker notification preferences
- **Current implementation:** none. Every outbox event goes to every active device of the recipient while
  notifications are on. Categories: customer `booking_update`, `booking_cancelled`, `extra_work_proposed`; worker
  `offer_new`, `offer_expired`, `job_cancelled`, `extra_work_decided`. The only control is the Android/iOS system
  setting.
- **Outstanding decision:** may any category be switched off, and which are always on? The options are (a) OS only,
  (b) in-app per-category opt-out, (c) Android notification channels per category. Cycle 5 engineering recommended (c).
- **Business impact:** muted offers lower acceptance; customers expect booking-status pushes.
- **Technical dependencies:** (c) is client-only (channel ids in both apps plus `android.notification.channel_id` in
  the FCM payload). (b) needs a backend model, a migration and an API.
- **Sequence:** decide before staging UAT. Implement in WS8 after WS2. Test with real FCM in staging (test 4 and 5).

### 2.2 D3: quiet hours and notification wording
- **Current implementation:** 24×7 delivery. Fixed English texts in `app/notifications/service.py`, with no address,
  phone or price. `offer_new` is high priority.
- **Outstanding decision:**
  - whether there are quiet hours, and their window and timezone
  - which categories are held
  - the final wording and languages
- **Business impact:** night pushes annoy customers; holding offers loses bookings.
- **Technical dependencies:**
  - quiet hours need a delivery hold in the `deliver` task, with a timezone setting
  - languages need per-recipient locale data, which doesn't exist today
  - wording changes touch the backend texts and the contract fixtures
- **Sequence:** decide before staging UAT. Wording is a small change; quiet hours are a moderate one (WS8).

### 2.3 D4: worker activation authority and prerequisites
- **Current implementation:**
  - Approval creates an inactive worker, and any `operations` staff member can activate it.
  - Readiness (territory, skill, qualification, capacity, schedule) is shown but **does not block** activation.
  - Deactivation needs a reason and is refused while the worker holds open jobs.
  - `worker_status_events` is an append-only audit.
  - **Staff role revocation is a hard delete without an audit record** (`app/staff/service.py:61-68`, `db.delete(grant)`).
- **Outstanding decision:**
  - who may activate (Operations, a new workforce-admin role, or two people)
  - which prerequisites block activation (none, readiness, training)
  - whether role revocation must be audited (Cycle 5 engineering recommended yes)
- **Business impact:** onboarding speed against workforce quality. One compromised Ops account can activate anyone.
- **Technical dependencies:**
  - blocking readiness touches only the activation service and its tests
  - a new role needs a staff role enum value, the admin UI and a migration if roles are constrained
  - a revocation audit needs a new table and migration (`0027`), plus a CLI change
- **Sequence:** the revocation audit can be built independently once approved (WS3). The activation rules follow the decision (WS8).

### 2.4 D5: KYC document storage and retention
- **Current implementation:**
  - Only the document type, **the last 4 characters**, a declaration flag, the review status, the reason and the
    reviewer are stored; no images or full numbers.
  - The required documents default to `aadhaar,bank,photo`.
  - No retention or deletion rule exists for applications; the tables are `ondelete=RESTRICT`.
- **Outstanding decision:**
  - the KYC method: (a) last 4 + declaration, (b) images in private Blob, or (c) a licensed KYC provider
  - the required documents
  - retention periods (approved, rejected, deactivated)
  - legal review (Aadhaar Act and regulations, DPDP Act 2023)
- **Business impact:** verification strength against onboarding friction and compliance cost.
- **Technical dependencies:** (b) needs Blob storage (WS5) and the evidence pattern; (c) needs a provider contract and
  credentials. Retention needs a deletion job, like decision G.
- **Sequence:** (a) is sufficient for staging if the Owner agrees. The production method needs legal review first.

### 2.5 D6: out-of-hours escalation
- **Current implementation:**
  - The alert board and acknowledgements are built.
  - Escalation sends each unacknowledged high alert once through `AlertNotifier`, which is **mock only**.
  - `INSTANT_ALERT_ESCALATION_AFTER_MINUTES` and `INSTANT_ALERT_ONCALL_RECIPIENTS` have no defaults.
  - **Production refuses the escalation flag** (`app/core/config.py:264-270`).
- **Outstanding decision:**
  - channel and provider (SMS with a DLT-registered sender, WhatsApp Business, voice, email, an on-call tool)
  - recipients and rota, the delay N, business hours, timezone and holidays
  - level 2 and digests
  - whether a never-run scheduler task pages
- **Business impact:** unattended no-candidate jobs or a stalled scheduler at night mean missed bookings.
- **Technical dependencies:**
  - a real `AlertNotifier` implementation and provider credentials (Key Vault)
  - lifting the production guard only after the channel exists
  - an inbound acknowledgement webhook, if wanted, needs its own secret
- **Sequence:** decide the provider early, because procurement and DLT registration take time. Build after WS5/WS6.
  Staging can run with the board only and the flag off.

### 2.6 D8: extra-work payment policy
- **Current implementation:**
  - Worker proposes; customer approves or declines; every change is audited.
  - `charge_status` is always `not_collected` (a CHECK constraint), and no code path collects.
  - Options A–D are in `docs/cycle4_extra_work_payment_architecture.md`; engineering recommended A.
- **Outstanding decision:** the seven questions of that document's §4:
  1. option and timing
  2. non-payment
  3. refunds and disputes
  4. the worker's share
  5. GST and invoicing
  6. caps
  7. cancellation after approval
- **Business impact:** today approved extra work is free unless it is collected offline.
- **Technical dependencies:** Razorpay test mode verified for bookings first (WS6). Prices and GST final (2.8).
  Option A reuses the Cycle 2 payment path and needs a migration that relaxes the CHECK constraint.
- **Sequence:** after the prices/GST decision and after Razorpay test-mode booking payments pass on staging. Staging
  tests approval only (uncollected) until then.

### 2.7 Earlier decisions A–I (`platform_readiness_and_open_decisions.md` §2)

| | Decision | Current implementation | Dependencies / blocks |
|---|---|---|---|
| A | Worker earnings ledger: amounts, commission, deductions, payout timing, re-cleans (11 questions in `phase2_8a_worker_earnings_ledger_proposal.md` §5) | No backend earnings code; the app uses a mock policy | Showing any earnings to workers; D8 question 4 depends on it |
| B | Issue closure without a re-clean: which role, and whether it is allowed during a follow-up | The close route is deliberately not built | Resolving legacy jobs, and issues that are not re-cleaned |
| C | Follow-up withdrawal: who may withdraw a mistaken follow-up | No cancel status for follow-ups | Correcting a mistaken re-clean |
| D | U4/U6/U7 wording and count details | The clients implemented an interpretation | — |
| E | Incident and safety beyond the MVP: I-5 statuses, I-2/I-3 real alerting and a Safety role, I-7 incident evidence, the real Operations contact number, scope-change follow-ups (13 decisions in `phase2_8b_…`) | Incident MVP (2.8C) and scope-change MVP (2.8D) built | Field safety reporting in production; it overlaps with the D6 channel |
| F | Customer–worker communication (contact, calls, messages): API and privacy rules | No backend API | In-app contact |
| G | Evidence retention deletion: authorisation, the deletion job, legal holds | 180 days approved; `retention.py` reports blockers only | Any evidence deletion |
| H | Soft-delete retention for deleted RAW uploads (14 days proposed) | Phase 2.5E document | Storage provisioning (WS5) |
| I | Whether **profile** builds count as release builds | **The code already treats them as release builds in both apps** (inconsistency 1.3 #2) | Confirm and close |

**Sequence:** I is a confirmation. G and H are needed before real evidence storage holds production data (staging
can proceed with test data). E's alerting should be decided together with D6. A, B, C, D and F are not staging blockers
unless the Owner wants those features in staging UAT.

### 2.8 Final service prices and GST
- **Current implementation:**
  - `app/pricing/price_book.py` holds three entries, all `provisional`: `bathroom-basic` ₹499, `bathroom-full-deep`
    ₹999 and `bathroom-heavy-duty` ₹1,499, exclusive of GST.
  - GST comes from `INSTANT_GST_RATE_BPS`, default 1800 = 18%, rounded half-up per paisa.
  - Production refuses `INSTANT_PRICING_ENABLED` while any price is provisional, and payments require pricing.
- **Outstanding decision (Cycle 2 decision 7):**
  - final prices per package and version
  - GST rate and treatment (SAC code, invoice numbering, place of supply)
  - whether other cleaning packages get prices
- **Business impact:** no priced booking, and no payment, is possible in a production-mode environment until the
  final prices are set.
- **Technical dependencies:** changing entries to `final` in code (a versioned package and price), updating the
  contract fixtures, and checking the fail-closed guard. Invoicing is not built.
- **Sequence:** the Owner provides the price book and the GST position. Implement in WS8 before any staging payment
  test. D8 depends on it.

### 2.9 Bathroom Cleaning
- **Current implementation:** packages, checklists and quotes exist. The customer flag
  `BATHROOM_CLEANING_CUSTOMER_ENABLED` defaults to false, and Cycle 2 decision 6 kept it disabled. Priced bookings
  (all Bathroom packages) therefore can't be validated by Ops (`service_unknown`).
- **Outstanding decision:** whether and when to enable it, together with its final prices (2.8) and the launch
  prerequisites in `docs/bathroom_cleaning_packages.md`.
- **Business impact:** today it is the only priced service. The payment and extra-work flows cannot be exercised on
  a real priced booking without it.
- **Technical dependencies:** prices final (2.8); worker skills and qualifications for the service; the checklists
  are already present.
- **Sequence:** decide with 2.8. If it stays disabled, staging payment tests need another priced package.

---

## 3. Staging infrastructure readiness (Task 3)

Legend: ✅ ready in code/docs · ⚠️ partial · ❌ missing (external resource or Owner).

| Area | State | What exists | Missing prerequisites | Depends on |
|---|---|---|---|---|
| Azure Container Apps (API) | ❌ | The API image (D9-hardened, smoke-tested), `/health` and `/ready` probes, `FORWARDED_ALLOW_IPS` guard, runbook §6 deployment order | Subscription and resource group with a **budget alert**, registry, Container Apps environment, user-assigned identity, Log Analytics; API app definition (no ARM template exists for the API itself) | Owner approval of cost |
| Scheduler and jobs | ⚠️ | ARM templates (D7), flag-safe, 1 replica, no ingress; 3 job templates, all off by default | ARM `what-if` validation, the same environment and identity as the API, Key Vault refs | Container Apps environment |
| Azure PostgreSQL | ❌ | Production refuses non-TLS URLs; migration job plan; drift and offline checks | Flexible Server (PG 16), TLS, PITR retention, network option (public with firewall vs private, runbook §10), the `DATABASE_URL` secret, restore drill | Owner: backup retention and network choice |
| Azure Key Vault | ❌ | All secret settings are `SecretStr`; templates reference Key Vault only | Vault, identity access policy or RBAC. Secrets: `DATABASE_URL`, `INSTANT_OTP_PEPPER`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, FCM service-account JSON | Vault |
| Azure Blob (evidence) | ⚠️ | `provision_evidence_staging.sh` (dry run), managed-identity design, signed reads, the live tests (`ECOHOMELY_AZURE_IT`) | The storage account and containers, the retention decisions G/H, a run of the live evidence tests | Owner approval; G/H |
| Firebase staging | ❌ | Customer staging flavour expects project `ecohomely-staging`, with fail-closed placeholders; the worker takes dart-defines | Project, Phone Auth, Android and iOS app registrations, restricted API keys, `google-services.json` / `GoogleService-Info.plist` (customer), SHA-1/256 of the release keys | Signing keys; worker id/flavour decision |
| FCM | ❌ | Backend FCM provider, the file-mounted credential design, the client registration flow | FCM service account (Key Vault secret file); APNs key for iOS | Firebase staging |
| Razorpay test mode | ❌ | Razorpay provider, signature and webhook verification, server-side capture check, idempotency, `expire-unpaid` | Test-mode key id, secret, webhook secret; webhook URL (needs the domain) | Owner approval to test payments; prices (2.8) |
| Microsoft Entra (staff) | ⚠️ | Backend JWT verification (`staff_auth_provider=entra`), admin MSAL, dev auth refused with Entra | API and SPA app registrations, scope `access_as_user`, redirect URI (needs the admin domain), tenant id, staff object ids and their grants | Domain |
| TLS and CORS | ⚠️ | HSTS setting (`HSTS_MAX_AGE_SECONDS`, default 0), production refuses `http://` origins, exact-origin validation, proxy headers trusted only from `FORWARDED_ALLOW_IPS` | Domains and certificates (API, admin), the exact staging CORS origin list, the HSTS value, the ingress CIDR | Domain |
| Android release signing | ❌ | Customer fails closed; worker falls back to debug (§4) | Upload keystores for both apps (`key.properties`, outside git), Play App Signing decision, SHA fingerprints into Firebase | Owner/Play Console |
| iOS | ❌ | Location and camera usage strings | Apple Developer team, a push entitlement (`aps-environment`), `remote-notification` background mode, `GoogleService-Info.plist`, APNs key; customer staging bundle id; the worker bundle id (`com.ecohomely.ecohomelyWorker`) differs from its Android id | Apple account; Owner id decision |

Dependency chain: budget and subscription → resource group → (registry, environment, identity, Log Analytics,
Key Vault, PostgreSQL, storage) → domain and certificates → Entra redirect URIs and the Razorpay webhook URL → API
deployment → scheduler and jobs → client builds pointing to the staging API.

---

## 4. Security and release readiness (Task 4)

| Item | Current state (verified today) | Risk | Plan (WS) |
|---|---|---|---|
| Docker vulnerabilities | Image `ecohomely-api:c5-d9`: 199 OS advisories (HIGH 43, MED 73, LOW 64, UNKNOWN 19), 11 distinct HIGH CVEs, **0 fixable**, no exceptions. The security scan fails by design. **Not a security clearance.** | Accepted residual until fixes ship or the base changes | WS10: re-scan cadence; Owner decision on option D (time-boxed grouped exceptions) or E (distroless spike) |
| Customer release safeguards | Fail-closed signing; dev flavour release refused; staging/prod need real Firebase config; https-only API; release verifier (permissions, signing, Firebase id) | Low | Run the full verifier on the first real staging artifact (WS6) |
| Worker release safeguards | **No fail-closed signing** (debug fallback with a warning, `android/app/build.gradle.kts:65-69`); no flavours; permission verifier exists (D1) but is **not in its CI** | A debug-signed APK can be distributed by mistake; one id across all environments | WS2 |
| Android permissions | D1 accepted: the same 8 + own DYNAMIC_RECEIVER in both apps, verified on the worker APK and the customer release merges | Low | WS1 adds the worker verifier to CI |
| Worker `allowBackup` | **Unset** in `AndroidManifest.xml` (Android default: true). The customer app has `false`. | The app's data (including the Firebase session) can enter device or cloud backups | WS2 (Owner instruction needed) |
| Worker HTTPS-only API | **No check:** `BackendConfig.fromEnvironment` accepts any `ECOHOMELY_API_BASE_URL` (default `http://127.0.0.1:8000`). Platform cleartext defaults still block `http` on Android 9+ | A misconfigured release could target a wrong or insecure URL | WS2 (mirror the customer `https` rule for release and profile) |
| iOS push | No entitlements file, no `UIBackgroundModes`, no `GoogleService-Info.plist` in either app | iOS push cannot work | WS7 |
| Staff role revocation audit | `revoke_role` deletes the grant row (`app/staff/service.py:66`); no who/when record. Member deactivate/activate is a safe flag. | Undetectable privilege changes | WS3 (Owner approval: D4) |
| Logging and request IDs | `app/core/logging.py`: plain `basicConfig` text; no request or correlation id anywhere in `app/` | Incidents can't be traced across API, scheduler and jobs; staging test evidence ("request ids") can't be produced | WS3 |
| Git remotes and CI | No remote in any repository; `.github/` untracked in all four; CI never ran; about 1,400 uncommitted files across the four repositories; the only backup is the 2026-10-10 baseline on the same disk | **Highest risk:** one disk failure loses Cycles 1–5 | WS1 (Owner: remotes, hosting, branch policy; authorisation to commit) |

---

## 5. Cycle 6 execution plan (Task 5)

### 5.1 Phases and ordering

| Phase | Workstreams | Can start | Blocked by |
|---|---|---|---|
| **P0: Protect the work** | WS1 | Immediately after the Owner provides remotes and authorises commits | Owner gate G1 |
| **P1: Independent engineering** (in parallel, no external resources) | WS2, WS3, WS4, WS10 (analysis) | After G1. Each item also needs its own Owner instruction (G2) | G1, G2 |
| **P2: External resources** (in parallel, Owner-led) | WS5, WS6, WS7 | After budget approval (G3) | G3; procurement |
| **P3: Owner-decision features** | WS8 (one sub-item per decision) | As each decision arrives | Decisions §2 |
| **P4: Staging deployment and integration tests** | WS9 | When P2 is complete and the P1 items needed for staging are merged | P1, P2, G4 |
| **P5: Staging sign-off** | — | All 13 staging tests pass with evidence | Owner gate G5 |

### 5.2 Workstreams

#### WS1: Source control and CI (P0)
- **Scope:**
  - create the remotes the Owner chooses
  - commit the uncommitted work in reviewed, logical batches (per cycle or module), **never** with destructive
    commands, after a full SHA-256 snapshot
  - push
  - enable the four existing CI workflows; add the worker release permission verifier to the worker CI
  - rerun the Admin suite on Node 24
  - decide the Python CI pin (3.12.4 vs the image's 3.12.16)
  - branch protection
- **Dependencies:** Owner: hosting provider, organisation, visibility, branch names (`main` vs `master`), secret
  scanning (the Phase 2.10C/E reports exist), runner access to the client repositories for the contract gate.
- **Files:** git metadata only; `.github/workflows/*.yml` (activation, plus a small worker CI addition).
- **Acceptance:**
  - every uncommitted file committed exactly as it is (snapshot hashes match the commit tree)
  - all four CI pipelines green on the pushed state
  - secret scan clean
  - no `.env`, keystore or credential committed
- **Tests:** all four full suites in CI; backend PG suite plus gates; customer release fail-closed job; the Admin
  build on Node 24.
- **Gate G1:** the Owner provides remotes and authorises committing and pushing.
- **Risk / rollback:** committing a secret by mistake. Mitigations: pre-commit secret scan, review of `.gitignore`
  coverage, a commit-batch plan reviewed first. A wrong batch can be reverted with a new commit (no history rewrite
  once pushed).

#### WS2: Worker release hardening (P1)
- **Scope:**
  - (a) `android:allowBackup="false"`, plus backup and data-extraction rules matching the customer app
  - (b) release and profile builds require an `https://` API URL, mirroring the customer `BackendConfig` rule
  - (c) fail-closed release signing like the customer app, with an explicit local opt-out
  - (d) *optional, needs an id decision:* flavours dev/staging/prod and aligned iOS/Android ids
- **Dependencies:** Owner instruction for each item. (d) needs the Owner's id decision before any Firebase or Play
  registration (WS6), because ids are hard to change afterwards.
- **Files:**
  - `android/app/src/main/AndroidManifest.xml`, `android/app/src/main/res/xml/*` (new)
  - `lib/core/backend/backend_config.dart`
  - `android/app/build.gradle.kts`
  - for (d): `ios/Runner.xcodeproj`
  - worker tests under `test/core/`
- **Acceptance:**
  - a release APK without `key.properties` is refused
  - a release or profile build with an `http://` URL is refused at start-up with a clear message
  - the merged release manifest shows `allowBackup=false`
  - the D1 permission verifier still passes
- **Tests:** unit tests for the URL rule and its release/profile matrix; a Gradle check like the customer
  "release fails closed" CI job; the full worker suite; the permission verifier on a rebuilt APK.
- **Gate G2-W.**
- **Risk / rollback:** developers lose the debug-signed release convenience (the opt-out flag covers local use).
  Flavours change install ids: do them only before any external registration.

#### WS3: Backend observability and staff audit (P1)
- **Scope:**
  - (a) a request-ID middleware: accept or generate `X-Request-ID`, return it, include it in every log record
    and in error responses (no personal data in logs)
  - (b) an optional JSON log format (`LOG_FORMAT=json`) for Log Analytics
  - (c) a run id in scheduler and job logs
  - (d) a staff role grant/revoke audit: an append-only table (who, what, when, by whom, reason), written by
    `grant_role` and `revoke_role`; migration `0027`; the CLI requires an actor or reason
- **Dependencies:** (d) needs Owner approval (the D4 audit question). (a)–(c) need an instruction only.
- **Files:**
  - `app/core/logging.py`, `app/main.py`, `app/core/errors.py`
  - `app/scheduler/runner.py`, `app/*/ops.py` (log context only)
  - `app/staff/service.py`, `app/staff/cli.py`, `app/staff/models.py`
  - `alembic/versions/0027_*.py`
  - tests
- **Acceptance:**
  - every response carries `X-Request-ID`, and the same id appears in that request's log lines
  - a supplied id is accepted only if well-formed
  - JSON logs parse
  - revocation leaves an audit row, and grants and revocations are still idempotent
  - migration drift and offline checks pass at the new head
  - no secret or token appears in the logs
- **Tests:**
  - new middleware tests
  - log-capture tests (no `Authorization` or token values)
  - staff audit tests on SQLite and PostgreSQL
  - migration up/down tests
  - full PG suite plus every gate; contract fixtures if error bodies gain the id
- **Gate G2-B.**
- **Risk / rollback:** an error-body change affects the client contract fixtures (coordinate with the clients, or
  put the id in the header only). The migration is additive; downgrade drops the new table.

#### WS4: Staging runbook and configuration matrix (P1, documentation)
- **Scope:** update `staging_runbook.md` to the Instant stack:
  - every `INSTANT_*` flag and its staging value proposal (marked for the Owner)
  - secrets and Key Vault names
  - the FCM file mount
  - Razorpay test mode
  - the scheduler and jobs (D7 templates)
  - `DEPLOYMENT_ENV`, `HSTS_MAX_AGE_SECONDS`, `API_DOCS_ENABLED`, `FORWARDED_ALLOW_IPS`
  - the order of deployment, smoke tests and rollback
  - the 13 staging tests of Cycle 5 §8

  Also: close or confirm decision I; record inconsistency 1.3 #2.
- **Dependencies:** none for drafting; the Owner reviews the flag proposals.
- **Files:** `docs/staging_runbook.md`, `docs/platform_readiness_and_open_decisions.md`.
- **Acceptance:** every setting in `app/core/config.py` that staging needs appears in the matrix, with its source
  (plain setting or Key Vault); `check_config_profiles.py` staging profile matches the runbook.
- **Tests:** none (documentation); optionally a doc-consistency test that lists the settings.
- **Gate:** Owner review.
- **Risk:** low.

#### WS5: Azure staging infrastructure (P2, Owner-led)
- **Scope:**
  - subscription, resource group, **budget alert first**
  - registry, Container Apps environment, user-assigned identity, Log Analytics
  - Key Vault; PostgreSQL Flexible Server (PG 16, TLS, PITR); evidence storage (the existing script with `--apply`)
  - an API container app definition (new template)
  - the scheduler and job templates via `what-if`, then `create`
  - domains and certificates
- **Dependencies:** G3 (cost); network and backup decisions (runbook §10); G and H for storage; WS4 matrix.
- **Files:** `deploy/azure/*` (an API template to be added; parameter files kept out of git).
- **Acceptance:**
  - `what-if` clean for every template
  - resources tagged; no secret in templates or parameters
  - managed identity used everywhere (no keys or SAS)
  - restore drill done
  - budget alert verified
- **Tests:**
  - `tests/test_deploy_scheduler_config.py` and a new API template test
  - live evidence tests (`ECOHOMELY_AZURE_IT=1`) against the staging storage
  - runbook smoke tests 1–7
- **Gate G3** (budget), then **G4** (go-ahead to deploy).
- **Risk / rollback:** cost (budget alert, minimum SKUs); a misconfigured network (start with the approved option);
  everything in one resource group, so it can be removed as a unit; the scheduler is stopped by deleting its app.

#### WS6: Identity, credentials and signing (P2, Owner-led)
- **Scope:**
  - Firebase `ecohomely-staging`: Phone Auth, app registrations, restricted keys, the FCM service account into Key
    Vault
  - Android upload keystores for both apps, with SHA-1/256 registered
  - customer `google-services.json` for staging
  - worker dart-defines for staging
  - Entra API and SPA registrations, scope, redirect URI, staff grants (through the CLI, audited once WS3 lands)
  - Razorpay test-mode keys and the webhook
  - `INSTANT_OTP_PEPPER`
- **Dependencies:** WS2(d) id decision (worker) before Firebase and Play registration; domains (WS5) for Entra and
  Razorpay URLs.
- **Files:** none in git (secrets stay out). Client config files are added only where the build expects them and git
  ignores them, per the existing design.
- **Acceptance:**
  - the customer staging release builds and passes the full customer release verifier
  - the worker staging build signs with its upload key and passes the permission verifier
  - Entra sign-in works for both roles, and a user with no grant gets 403
- **Tests:** customer release verifier; worker permission verifier; backend `config_check` with the staging profile;
  staging tests 1–3.
- **Gate:** the Owner owns every account and key; engineering never holds production keys.
- **Risk / rollback:** a lost upload key is serious (Play App Signing reduces it); keys can be rotated in Firebase,
  Razorpay and Entra.

#### WS7: iOS readiness (P2)
- **Scope:** for both apps:
  - the push capability (`aps-environment`), the `remote-notification` background mode
  - `GoogleService-Info.plist` per environment
  - APNs key in Firebase
  - customer staging bundle id or scheme
  - the worker bundle id decision (`com.ecohomely.ecohomelyWorker` vs Android `com.ecohomely.ecohomely_worker`)
- **Dependencies:** Apple Developer account (Owner); Firebase staging (WS6); macOS build machine (none in this
  workspace).
- **Files:** `ios/Runner/*.entitlements` (new), `ios/Runner/Info.plist`, `ios/Runner.xcodeproj/project.pbxproj` in both apps.
- **Acceptance:** an iOS staging build receives a push and opens the deep link; no permission prompt at launch.
- **Tests:** the existing push coordinator tests; a manual device test (staging tests 4–5 on iOS).
- **Gate:** the Owner decides whether iOS is in staging scope at all. If not, WS7 moves after Android staging.
- **Risk:** no macOS here; it can't be built or verified locally.

#### WS8: Owner-decision features (P3, one sub-item per decision)

| Sub-item | Starts after | Main modules | Acceptance (summary) |
|---|---|---|---|
| WS8-D2 notification channels/preferences | D2 | both apps' push setup; `app/notifications/service.py` payload | categories map to channels; the chosen always-on rule holds |
| WS8-D3 quiet hours and wording | D3 | `app/notifications/service.py`, the scheduler `deliver` task, settings, contract fixtures | held categories are delivered after the window; texts carry no personal data |
| WS8-D4 activation rules / roles | D4 | `app/activation/*`, staff roles, admin activation page | blocked activation explains the missing prerequisite; audit intact |
| WS8-D5 KYC retention / method | D5 + legal | `app/onboarding/*`, retention job | retention job deletes per the decision; nothing outside the decision is stored |
| WS8-D6 escalation channel | D6 + provider | `app/alerts/escalation.py` (real notifier), config guard | real delivery on staging; production guard lifted only with the channel configured |
| WS8-D8 extra-work collection | D8 + 2.8 + Razorpay test mode | `app/extra_work/*`, `app/payments/*`, migration (CHECK constraint) | collection per the decision in test mode; refunds per policy |
| WS8-Prices/GST | 2.8 | `app/pricing/price_book.py`, contract fixtures | entries `final`; production pricing guard passes; quotes match the book |
| WS8-Bathroom | 2.9 + 2.8 | settings, Ops validation | priced bookings validate and dispatch |
| WS8-A–I | each decision | per decision | per decision |

Required tests for every WS8 item:
- the backend full PG suite and gates
- both client suites if the contract changes
- updated contract fixtures, patched individually: never run `tests.contract.export`
- new tests that pin the decision

Each needs the Owner's written decision (gate G2-D). Risk is per feature. Every new behaviour stays behind its flag
(off by default) for rollback.

#### WS9: Staging deployment and integration tests (P4)
- **Scope:** deploy in the runbook's order:
  1. migration job
  2. API
  3. scheduler
  4. jobs, enabled one at a time
  5. client staging builds

  Then run the 13 staging tests of Cycle 5 §8 with evidence: screenshots, request ids (from WS3), database rows.
- **Dependencies:** WS1–WS6 complete, plus WS7 if iOS is in scope; flag values approved in the WS4 matrix.
- **Acceptance:**
  - all 13 pass
  - no 5xx; no secrets in logs
  - scheduler outage, kill and lease tests pass
  - real payment collection stays off unless the Owner approves Razorpay **test mode**
  - escalation stays off until D6
- **Gate G4** (deploy) and **G5** (sign-off).
- **Risk / rollback:**
  - roll back the API revision (single-revision mode keeps the previous image digest)
  - migrations are additive with guarded downgrades
  - flags can be turned off; the scheduler can be deleted
  - staging data is test data only (`C6-TEST-*`)

#### WS10: Container vulnerability posture (P1 analysis; changes need Owner approval)
- **Scope:**
  - a scheduled re-scan cadence (e.g. weekly, pinned Trivy)
  - track Debian fixes for the 11 HIGH CVEs
  - re-pin the base image when a digest ships fixes
  - prepare the Owner's choice between option D (time-boxed, grouped exceptions with expiry) and option E (a
    distroless or Chainguard spike, measured against the full suite and smoke test)
- **Dependencies:** WS1 (CI to run the scan); the Owner's decision on D or E.
- **Files:** none until approved; later `Dockerfile` and `scripts/security/*`.
- **Acceptance:** a scan report per cadence; any re-pin passes build, smoke, the full suite and a scan with no new
  findings.
- **Tests:** smoke test, full PG suite, Trivy.
- **Gate:** Owner (exceptions or a base change).
- **Risk:** a base change can break the runtime; keep the current digest as the rollback.

### 5.3 Owner approval gates

| Gate | Decision needed | Unblocks |
|---|---|---|
| **G1** | Git hosting, remotes, branch names and protection; authorisation to commit and push the existing work | WS1, and with it CI for everything else |
| **G2-W / G2-B** | Instruction for each engineering hardening item (worker allowBackup, https rule, fail-closed signing, flavours/ids; request IDs, JSON logs, staff audit) | WS2, WS3 |
| **G2-D** | Each business decision: D2, D3, D4, D5, D6, D8, A–I, prices and GST, Bathroom Cleaning | the matching WS8 item |
| **G3** | Azure budget, subscription, region, network option, backup retention; Firebase, Apple, Play, Entra and Razorpay accounts | WS5, WS6, WS7 |
| **G4** | Go-ahead to deploy staging with the approved flag matrix | WS9 |
| **G5** | Staging sign-off on the 13-test evidence | anything beyond staging (production stays NOT APPROVED) |

### 5.4 Risks across the cycle

| Risk | Likelihood / impact | Mitigation |
|---|---|---|
| Loss of uncommitted work (no remote) | Medium / critical | G1 first; until then, keep the SHA snapshots and consider an Owner-held offline copy |
| Secrets committed during WS1 | Low / high | Secret scan before the first push; `.gitignore` review; batch review |
| Identifier lock-in (worker id, bundle ids) | Medium / high | Decide WS2(d) before any Firebase or Play registration |
| Cloud cost overrun | Low / medium | Budget alert before any resource; minimum SKUs; one resource group |
| Owner decisions arrive late | High / medium | Staging can proceed with the features flagged off; WS8 items are independent |
| Docker HIGH advisories remain | Certain / medium | WS10 cadence; documented, no clearance claimed |
| No macOS for iOS | Certain / medium | iOS staging scope is an Owner decision (WS7) |

---

## 6. Findings and blockers (consolidated)

**Blockers to staging (external or Owner):**
- no git remotes or CI (G1)
- no Azure resources or budget approval (G3)
- no Firebase staging project, FCM service account or APNs key
- no Android upload keys
- no Entra staging registrations
- no Razorpay test-mode keys
- no domain or certificates
- provisional prices only, and Bathroom Cleaning disabled
- open decisions D2–D6, D8, A–H (I to confirm)

**Engineering findings (each needs an Owner instruction before any change):**
1. The worker release build falls back to debug signing (new in this audit).
2. Worker `allowBackup` is unset.
3. The worker has no https-only API rule.
4. The worker has no flavours, and its iOS and Android ids differ.
5. iOS push is not configured in either app.
6. Staff role revocation is a hard delete without an audit record.
7. No request IDs; plain-text logs.
8. The staging runbook predates the Instant cycles.
9. The worker CI does not run the release permission verifier.
10. Toolchain gaps: Node 22 locally vs 24 in Admin CI; Python 3.12.4 CI pin vs 3.12.16 image.
11. Decision I is stale against the code.
12. The Admin suite was not rerun in Cycle 5.

**Not blockers (accepted and documented):**
- the residual Docker advisories (D9, no clearance)
- ARM `what-if` pending (D7)

## 7. Preservation check (this task)

A snapshot of all four repositories was taken before and after writing this report, with the SHA-256 of every
uncommitted file.
- The only new file is `docs/instant_cycle6_readiness_plan.md` in the backend.
- All four HEADs are unchanged: backend `b369f1b`, worker `bf90711`, customer `8269740`, admin `72ee887`.
- No stashes.
- Every pre-existing uncommitted file has an identical hash.
- No commits, pushes, deployments, Azure, Firebase or Razorpay access.

The result is recorded in the completion message for this task.
