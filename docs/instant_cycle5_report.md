# ECOHOMELY Instant: Cycle 5 report (integration decisions and staging readiness)

Date: 2026-11-12. Executor: Claude Code.

Status: **audit and readiness phase complete. Nothing that needs an Owner decision was changed.** This report is for ChatGPT and the Owner to review.

What this cycle did not do:
- No commits, pushes, deployments or production migrations.
- No cloud resources, charges or live payments.
- No change to Regular Services.
- No secret values were read or printed.

**Cycle 5 changed no source code.** The only file added is this report. Every other output is a local, git-ignored build artefact or a scratch file:
- the worker release APK and Gradle intermediates
- the customer merged manifests
- the local image tag `ecohomely-api:c5`
- the scan reports

## 1. Repository audit

| Repository | HEAD | Commits | Remote | Uncommitted entries | Stashes |
|---|---|---|---|---|---|
| Backend `instant/ecohomely_backend` (FastAPI/PostgreSQL) | `b369f1b` (main) | 2 | **none** | 555 (incl. this report) | 0 |
| Customer `instant/customer/ecohomely_customer` (Flutter) | `8269740` (main) | 1 | **none** | 359 | 0 |
| Worker `instant/worker/ecohomely_worker` (Flutter) | `bf90711` (main) | 1 | **none** | 291 | 0 |
| Admin `dashbord/ecohomely-admin` (React Router/TS) | `72ee887` (master) | 2 | **none** | 221 | 0 |

Nearly all Cycle 1–4 work is **uncommitted**. Each repository has a `.github/workflows/ci.yml`, but none is tracked, and with no remote **CI has never run**.

**Reports read:**
- Cycle 1: there is **no separate Cycle 1 report**. Cycle 1 is recorded as `docs/instant_api_contract_v1.md` ("Cycle 1, as implemented"), and later reports refer back to it.
- `docs/instant_cycle2_report.md`, `instant_cycle3_report.md`, `instant_cycle4_report.md`
- `staging_runbook.md` (Phase 2.9A, **not executed**)
- `phase2_9b_staging_assessment.md`, `platform_readiness_and_open_decisions.md`
- the security reports `m10_r5_*`, `cycle4_r5_image_review.md`, `m9c3_3_security_scanning.md`

**Migration history:**
- 26 linear revisions, `0001_baseline` … `0026_instant_cycle4`.
- Head `0026_instant_cycle4`, confirmed today by the offline-migration and drift checks (NO DRIFT on a fresh disposable database, including a downgrade to base and a fresh upgrade).
- Instant added `0024_instant_batch_a` (Cycle 2), `0025_instant_cycle3` and `0026_instant_cycle4`. Cycle 1 added no migration.
- Every migration since 0023 is additive, with downgrades guarded.

**State actually checked, not assumed:**
- **Snapshot:** a hash snapshot of every uncommitted file in all four repositories, compared with the one taken at the end of Cycle 4 verification (2026-11-12). The only difference is the Cycle 4 report document. So the full-suite evidence of that verification describes the code as it is now:
  - backend PostgreSQL 3,204 passed / 0 failed
  - customer 989 passed
  - worker 1,287 passed
  - admin 746 passed
  - live E2E 48/48 and the cross-app sequence 6/6
- **Re-run today on the disposable PostgreSQL:** one test per cycle plus the cross-repository contract gate (`ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`) — **186 passed, 0 failed**:
  - Cycle 1: `test_pricing_quote`, `test_offer_job_summary`, `test_auto_territory`
  - Cycle 2: `test_instant_batch_a`, `test_instant_cycle2_owner_decisions`
  - Cycle 3: `test_instant_cycle3`
  - Cycle 4: `test_instant_cycle4`, `test_migration_0026_cycle4`
- **The backend image** was rebuilt from the current tree and passed the repository's runtime smoke test (§5.5).

## 2. Current implementation status

| Area | Present and verified | Flag(s), default off | Not done / external |
|---|---|---|---|
| Cycle 1: catalogue, price quote, offer job summary, auto territory | yes | `INSTANT_PRICING_ENABLED`, `INSTANT_AUTO_TERRITORY` | Prices are **provisional placeholders**, and production refuses pricing (Owner decision 7, GST) |
| Cycle 2: payments (mock / Razorpay adapter), cancellation, payment expiry | yes (mock) | `INSTANT_PAYMENTS_ENABLED`, `PAYMENT_PROVIDER`, `INSTANT_CANCELLATION_ENABLED` | No Razorpay keys or test-mode end-to-end run. `expire-unpaid` is not scheduled. Bathroom Cleaning is still disabled |
| Cycle 3: OTP, notification outbox, extra work, auto-dispatch, onboarding/KYC, alerts | yes | `INSTANT_OTP_ENABLED`, `INSTANT_NOTIFICATIONS_ENABLED`, `INSTANT_EXTRA_WORK_ENABLED`, `INSTANT_AUTO_DISPATCH_ENABLED`, `INSTANT_WORKER_ONBOARDING_ENABLED`, `INSTANT_OPERATIONS_ALERTS_ENABLED` | Extra work is never collected (`not_collected`) |
| Cycle 4: FCM client wiring, Firebase applicant session, activation, scheduler, alert board, escalation (mock) | yes | `INSTANT_WORKER_ACTIVATION_ENABLED`, `INSTANT_SCHEDULER_ENABLED`, `INSTANT_ALERT_ACKS_ENABLED`, `INSTANT_ALERT_ESCALATION_ENABLED`; clients `ECOHOMELY_INSTANT_CYCLE4_ENABLED`, `ECOHOMELY_PUSH_PROVIDER`, `VITE_INSTANT_CYCLE4_ENABLED` | Real FCM is unverified. Escalation is mock-only and production refuses it |

**Production safety guards** (`app/core/config.py`), confirmed present. With `APP_ENV=production` the API refuses to start when:
- dev auth or the Firebase emulator is configured
- a provider is not real: customer and worker auth must be Firebase, staff auth must be Entra, and evidence storage must be `azure_blob` with `EVIDENCE_STORAGE_REQUIRED=true`
- the remote database URL has no TLS
- a CORS origin is not `https`
- the API docs are enabled
- pricing is on with placeholders
- the payment provider is `mock`
- OTP is on without a pepper
- notifications are on without `fcm`
- escalation is enabled at all

The public-`/docs` blocker from earlier audits is **resolved**: `API_DOCS_ENABLED` defaults to off in production, and enabling it there is refused.

## 3. Owner decision register

Each row: current implementation · options · recommendation (engineering view only) · business impact · security impact · what needs Owner approval. **No decision has been taken on the Owner's behalf.**

### D1. Android `POST_NOTIFICATIONS` and `WAKE_LOCK` (and the rest of the push library's permissions)

**Current implementation:**
- No push permission is declared in either app's own manifest.
- The real release merge (§4) adds four permissions from libraries:
  - `POST_NOTIFICATIONS`, `WAKE_LOCK` and `com.google.android.c2dm.permission.RECEIVE` (from firebase_messaging / firebase-messaging 25.1.3)
  - `READ_GSERVICES` (from reCAPTCHA, pulled in by Firebase Auth)
- The customer release verifier lists `POST_NOTIFICATIONS`, `WAKE_LOCK` and `READ_GSERVICES` as *pending*, and does **not** list `c2dm.permission.RECEIVE`. A real customer release therefore **fails** the verifier ("outside the approved list"). That is correct fail-closed behaviour until the Owner decides.

**Options:**
- (a) Approve all four library permissions for both apps.
- (b) Approve them for the worker app only (job offers), and remove `firebase_messaging` from customer builds. The customer then gets no push.
- (c) Strip specific permissions with `tools:node="remove"`. This breaks FCM: `c2dm.RECEIVE` is required to receive pushes, and `POST_NOTIFICATIONS` is required to *show* them on Android 13+.
- (d) Defer push and remove the plugin from both apps.

**Recommendation:** (a). All four are normal or signature-level, except `POST_NOTIFICATIONS`, which is a runtime permission the user grants or refuses at a prompt. Removing any of them disables push. Add the approved set to the customer verifier, and give the worker app the same verifier (it has none).

**Business impact:** without push, workers learn of offers only while the app is open. Offers expire after 10 min by default, so this directly lowers acceptance.

**Security impact:**
- Low. No location, storage or contacts permission is added.
- Two components are exported, both guarded by `com.google.android.c2dm.permission.SEND`: `FirebaseInstanceIdReceiver` and `FlutterFirebaseMessagingReceiver`.
- `READ_GSERVICES` lets the app read Google Services settings (signature/legacy level).

**Owner approval needed for:** the exact permission list per app (extending D1), and when the in-app `POST_NOTIFICATIONS` prompt should appear.

### D2. Customer and worker notification preferences

**Current implementation:**
- None. There is no preference model, API or UI.
- Every event that the outbox generates (Cycle 3 rules) is recorded, and with the flag on it is pushed to every active device of the recipient.
- Categories:
  - customer: `booking_update`, `booking_cancelled`, `extra_work_proposed`
  - worker: `offer_new`, `offer_expired`, `job_cancelled`, `extra_work_decided`
- Android-level muting (system notification settings) is the user's only control.

**Options:**
- (a) No in-app preferences; rely on the OS settings.
- (b) Per-category opt-out, with transactional categories locked on (offers, cancellations, OTP-relevant updates).
- (c) Channels: Android notification channels per category, so the OS controls each one.

**Recommendation:** (c) for the first release. It needs no backend model, and the OS stores the preference. Move to (b) only if marketing or non-transactional messages are ever added.

**Business impact:** muted offer notifications lower acceptance. Customers expect booking-status pushes.

**Security impact:** none (no new data). Option (b) adds a small amount of personal data, the preferences themselves.

**Owner approval needed for:** whether any category may be switched off, and which categories are "always on".

### D3. Push quiet hours and wording

**Current implementation:**
- No quiet hours: delivery happens whenever the scheduler's `deliver` task runs.
- Wording is fixed in `app/notifications/service.py`. Examples:
  - "New job offer" / "New {service} job offer. Respond before it expires."
  - "Offer expired"
  - "Booking cancelled" / "Your {service} booking was cancelled."
  - "Job cancelled"
  - booking-update texts per job event
- The texts carry no address, phone number or price.
- `android.priority` is `high` for `offer_new` and `normal` for everything else.

**Options:**
- (a) Keep 24×7 delivery.
- (b) Quiet hours for customers only, holding non-urgent updates; workers are always notified while available.
- (c) Quiet hours based on the worker's availability: no offers are sent when unavailable (already true, since dispatch offers only to available workers).

Wording options: keep the generic texts, or add localisation (Hindi/Kannada) and brand tone.

**Recommendation:** (b) plus (c). Hold only customer `booking_update` messages that are not time-critical. Keep the texts free of personal data. Approve the final wording and languages before staging UAT.

**Business impact:** night-time pushes annoy customers. Suppressing offers would lose bookings.

**Security impact:** generic texts keep personal data off lock screens. Keep that rule.

**Owner approval needed for:** the quiet-hours window and timezone (IST?), which categories are held, the final wording, and the languages.

### D4. Worker activation authority and prerequisites

**Current implementation:**
- With `INSTANT_WORKER_ACTIVATION_ENABLED`, approval creates an **inactive** worker.
- **Any Operations-role staff member** can activate or deactivate. A reason is mandatory to deactivate, and deactivation is refused while the worker holds open jobs.
- Readiness (territory, skill, qualification, capacity, schedule) is **shown but does not block** activation.
- There is an audit trail (`worker_status_events`, append-only).

**Options:**
- (a) Keep: Operations decides, and readiness is informational.
- (b) Block activation until everything is ready.
- (c) Separate the duties: a new "workforce admin" role activates, or two people must agree.
- (d) Also require training or assessment completion (the Cycle 1 training module exists).

**Recommendation:** (b) for staging and launch, since an active but undispatchable worker receives nothing and confuses Ops. Keep (c) in view if the Operations team grows. Note the staff-role gap below.

**Business impact:** speed of onboarding against quality of the workforce.

**Security impact:**
- Activation grants a person access to customer addresses (through jobs).
- A single-role model means one compromised Ops account can activate anyone.
- **Gap found:** `app.staff.cli revoke` *deletes* the role grant row, with no audit of who revoked it or when. (`deactivate` / `activate` of a staff member is a flag and is safe.)

**Owner approval needed for:** who may activate, which prerequisites block it, and whether role revocation must be audited (engineering recommends yes).

### D5. KYC document storage and retention

**Current implementation:**
- Only `doc_type`, the **last 4 characters**, a declaration flag, the review status, the reason and the reviewer are stored (`worker_application_documents`).
- No image, file or full number is stored anywhere. Required documents default to `aadhaar,bank,photo`.
- No retention or deletion rule exists for applications or documents. Their tables use `ondelete=RESTRICT`, and their events are kept indefinitely.
- Evidence photos have a separate approved retention: 180 days from resolution, with deletion **not built** (decision G in `platform_readiness_and_open_decisions.md`).

**Options:**
- (a) Keep "last 4 + declaration"; physical verification happens outside the app.
- (b) Store document images in private Azure Blob (the evidence pattern: managed identity, signed short-lived reads, audited access) with a retention period.
- (c) Use a KYC provider (DigiLocker / Aadhaar offline e-KYC through a licensed partner), so only a verification reference is stored.

**Recommendation:** keep (a) for staging. For production, (c) is better than (b): Aadhaar numbers and images carry legal obligations (the Aadhaar Act and its regulations, the DPDP Act 2023), so storing them should be a deliberate legal decision. Define retention for rejected applications either way.

**Business impact:** verification strength against onboarding friction and compliance cost.

**Security impact:** storing images or full numbers creates high-value personal data. Today's design minimises it.

**Owner approval needed for:** the KYC method, the required documents, retention periods (approved, rejected, deactivated), and legal review.

### D6. Out-of-hours escalation recipients and channels

**Current implementation:**
- Alert board and acknowledgement are built.
- Escalation sends each unacknowledged high alert once, after N minutes, through `AlertNotifier`. Only a **mock** exists; it records `simulated` and the recipient count.
- `INSTANT_ALERT_ESCALATION_AFTER_MINUTES` and `INSTANT_ALERT_ONCALL_RECIPIENTS` have **no defaults**, and production refuses the escalation flag.
- Business hours are not modelled.
- A scheduler task that has never run is not escalated by age.

**Options (channels):** SMS (a DLT-registered Indian sender), WhatsApp Business API, a voice call service, email, or an on-call tool (PagerDuty / Opsgenie). The alternative is staffed hours with the board only.

**Recommendation:** for staging, email or the on-call tool's free tier to a test rota, with N = 10–15 min for high alerts. For production, SMS or an on-call tool with a two-level rota. The exact provider is the Owner's choice.

**Business impact:** unattended no-candidate jobs and stalled schedulers at night lead to missed bookings.

**Security impact:** recipients' numbers are personal data. Alert texts must stay generic (alert kind and id only), and a webhook secret is needed for any inbound acknowledgement.

**Owner approval needed for:**
- recipients and rota
- channel and provider (credentials)
- N, business hours and timezone, holidays
- level 2 and digests
- the alert thresholds carried over from Cycle 3
- whether a never-run scheduler task should page

### D7. Scheduler hosting, intervals and crash lease

**Current implementation:**
- `python -m app.scheduler run [--once]` runs four tasks: offer expiry, auto-dispatch, deliver, escalation.
- Intervals default to 60 s, 60 s, 30 s and 60 s.
- Each task has a lease with a TTL of **5 min budget + 10 min margin = 15 min**.
- Heartbeats, backoff and outage survival are verified, and the CLI is present in the image (§5.5).
- The Cycle 2 `expire-unpaid` job and the evidence maintenance jobs (`cleanup-raw` hourly, `integrity-check` daily) are **separate** and not in the scheduler.
- Nothing schedules any of them today.

**Options:**
- (a) Azure Container Apps **app** with min = max = 1 replica, no ingress, running `run`. It gets heartbeats and restarts automatically.
- (b) A Container Apps **scheduled job** every minute running `run --once`. It is cheaper, but the minimum granularity is 1 min, and `--once` runs only due tasks.
- (c) Run inside the API process. Not recommended: it scales with replicas and dies with requests.

Lease options: keep 15 min, or shorten it (for example a 2 min budget + 3 min margin). The trade-off is that a long-running batch could be overrun.

**Recommendation:**
- (a) for the scheduler, with the platform restart policy and an alert on `scheduler_stale`.
- Scheduled jobs for `expire-unpaid`, `cleanup-raw` and `integrity-check`, as `staging_runbook.md` already proposes.
- Keep the default intervals for staging.
- Consider a 5 min lease TTL once real batch timings are measured on staging.

**Business impact:** without a scheduler there is no automatic dispatch, offer expiry or push delivery, so Ops must act by hand.

**Security impact:** the scheduler needs only the database URL (Key Vault) and FCM credentials. No ingress means no attack surface.

**Owner approval needed for:** the hosting model and cost, intervals, the lease TTL, and whether two instances run for availability (both are safe because of the leases).

### D8. Extra-work payment policy

**Current implementation:**
- The worker proposes and the customer approves or declines. Every change is audited.
- `charge_status` is always `not_collected` (a CHECK constraint) and **no code path can collect**.
- Architecture options A–D are in `docs/cycle4_extra_work_payment_architecture.md`; engineering recommends A, a separate order per item through the Cycle 2 payment path.

**Options:** A (a separate order), B (a combined balance at completion), C (cash, recorded), D (pre-authorisation).

**Recommendation:** A, collected at completion, once Razorpay test mode is verified for bookings (Cycle 2 prerequisite). Do not enable collection on staging until D8 is approved. Staging tests approval only, which stays uncollected.

**Business impact:** today, approved extra work is free unless it is collected offline.

**Security impact:** A reuses the reviewed payment code (signature and webhook verification, idempotency). C adds cash-handling and fraud risk.

**Owner approval needed for:** the 7 questions in that document's §4: option and timing, non-payment, refunds and disputes, the worker's share, GST and invoicing, caps, and cancellation after approval.

### D9. Docker image package and setuid remediation

**Current implementation:**
- 205 OS findings, **0 fixable** (§5).
- No exceptions or allowlist exist; the security scan fails, by design.
- The image runs as uid 10001.
- 8 setuid-root and 3 setgid-shadow binaries are present.

**Options (simulated only, nothing applied):**
1. **Remove `mount`.** Not Essential, no reverse dependency, and the simulation removes only it. Removes the setuid `mount`/`umount` binaries and 6 records (4 HIGH).
2. **Remove `libncursesw6`.** Not Essential, no reverse dependency. Removes 2 records (1 HIGH, which stays open through `libtinfo6`/`ncurses-*`). Python's `curses` stops importing; the API doesn't use it.
3. **Strip setuid/setgid bits** from `su`, `newgrp`, `passwd`, `gpasswd`, `chfn`, `chsh`, `mount`/`umount` and `unix_chkpwd`, `expiry`, `chage`. The count is unchanged, but it removes the local privilege-escalation path that most HIGH OS advisories need.
4. **Not proposed:**
   - `login` and `apt`: apt warns they are essential.
   - `libsqlite3-0`: **Python's `_sqlite3` links it**, a runtime dependency.
   - Any Essential package: util-linux, bsdutils, perl-base, ncurses-base/bin, tar, diffutils, sysvinit-utils.
5. **Structural:** a distroless or Chainguard-style base (R5 option E), or time-limited grouped exceptions (option D).

**Recommendation:**
- Approve 1 and 3. Both are low risk, need a build-time guard (`! dpkg -s mount`, and a `find -perm` check that fails the build), and need the full verification afterwards: build, smoke test, scan, full suite.
- 2 is optional.
- Treat E as a separate project, with a spike on a distroless Python base.

**Business impact:** none while the API never mounts filesystems or switches user.

**Security impact:** reduced attack surface. The HIGH count drops from 47 to 43 (1), or 42 with (2).

**Owner approval needed for:** each removal individually, plus the re-scan cadence and the option D/E direction.

## 4. Android release permission audit

### 4.1 What was built, and why not more

- **Worker:**
  - Built: `flutter build apk --release --target-platform android-arm64`.
  - Artefact: a **real release APK**, `com.ecohomely.ecohomely_worker` 1.0.0 (code 1), targetSdk 36, 20,107,975 bytes, sha256 `18cc86af…789b907`.
  - Signed with the **Android debug key** (CN=Android Debug), because no `key.properties` exists. The worker build allows this with a warning, so the artefact is **not distributable**.
  - Permissions read from the APK with `aapt2 dump permissions`.
  - Sources from Gradle's `manifest-merger-release-report.txt`.
- **Customer:** no release APK or AAB can be built here, and the guards were **not bypassed**:
  - `dev` release builds are blocked (M9c.1).
  - `staging` and `prod` need `android/app/src/<flavour>/google-services.json` from the Owner's `ecohomely-staging` / `ecohomely-prod` projects. Neither exists, and both Dart option files are fail-closed placeholders.
  - Signing needs `key.properties`.

  Instead, Gradle's **release-variant manifest merge** (`:app:processStagingReleaseManifest`, `:app:processProdReleaseManifest`) was run. It is the same merge a release build performs, with every dependency, so its output is what a release APK would contain. It is **not** a release artefact, and it is not claimed as release verification. The customer release verifier must still be run on a real signed artefact.

### 4.2 Permissions (identical set in worker release APK, customer staging-release and prod-release merges)

| Permission | Protection | Source (merger blame) | In own manifest? |
|---|---|---|---|
| `INTERNET` | normal | app `src/main/AndroidManifest.xml`; also firebase_messaging | yes |
| `ACCESS_FINE_LOCATION` | **dangerous** (runtime) | app manifest (worker: arrival check; customer: map pin) | yes |
| `ACCESS_COARSE_LOCATION` | **dangerous** (runtime) | app manifest | yes |
| `ACCESS_NETWORK_STATE` | normal | firebase_messaging plugin; firebase-auth 24.2.0 | no |
| `WAKE_LOCK` | normal | firebase_messaging plugin; `com.google.firebase:firebase-messaging:25.1.3` | no |
| `POST_NOTIFICATIONS` | **dangerous** (runtime, Android 13+) | firebase_messaging plugin; firebase-messaging 25.1.3 | no |
| `com.google.android.c2dm.permission.RECEIVE` | normal (custom) | firebase-messaging 25.1.3; play-services-cloud-messaging 17.4.0 | no |
| `com.google.android.providers.gsf.permission.READ_GSERVICES` | Google Services (legacy) | `com.google.android.recaptcha:recaptcha:18.6.1` (via Firebase Auth phone sign-in) | no |
| `<applicationId>.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION` | signature (own) | androidx.core 1.18.0 | no |

**Added by the push library:** `WAKE_LOCK`, `POST_NOTIFICATIONS`, `c2dm.permission.RECEIVE` and (shared) `ACCESS_NETWORK_STATE`. **Added by other dependencies:** `READ_GSERVICES` (reCAPTCHA) and the androidx.core own-signature permission. There are **no** storage, camera, contacts, phone, SMS or background-location permissions.

**`POST_NOTIFICATIONS` and `WAKE_LOCK` are verified present** in the release merge of both apps (worker: in the APK itself).

### 4.3 Comparison and findings

1. **Customer and worker have identical permission sets.** They differ only in the own-signature permission's package.
2. **The customer release verifier would FAIL a real release.** `c2dm.permission.RECEIVE` is neither approved nor pending, while `POST_NOTIFICATIONS`, `WAKE_LOCK` and `READ_GSERVICES` are pending. This is correct fail-closed behaviour and is left unchanged (D1).
3. **The worker app has no release-permission verifier.** Equivalent coverage needs the D1 list.
4. **Worker `android:allowBackup` is not set.** Android Auto Backup is therefore **on** by default, and could include the signed-in session. The customer app sets `allowBackup="false"` (Owner decision M9c.1). Engineering recommends the same for the worker app; that needs an Owner instruction, because it changes app behaviour.
5. **Exported components in the worker release:**
   - `MainActivity` (launcher)
   - `GenericIdpActivity` and `RecaptchaActivity` (Firebase Auth callbacks)
   - two FCM receivers, guarded by `c2dm.permission.SEND`
   - `RevocationBoundService` (guarded)
   - `ProfileInstallReceiver` (guarded by `DUMP`)

   These are the expected library defaults, and no unguarded custom component was found.
6. **Cleartext traffic is not enabled**: targetSdk 36 blocks it by default. The customer app also refuses a non-`https` API URL in release. **The worker app has no such explicit check** (see §9).
7. **Identifier inconsistencies:**
   - Worker: Android `com.ecohomely.ecohomely_worker` vs iOS `com.ecohomely.ecohomelyWorker`.
   - The worker has no staging/prod flavours: one application id for every environment.
   - Customer: iOS has only `com.ecohomely.customer`, with no staging bundle id, while the Android staging id is `com.ecohomely.customer.staging`.

## 5. Docker vulnerability report

### 5.1 Scan record

| | |
|---|---|
| Image | `ecohomely-api:c5`, **rebuilt today from the current backend tree** (unchanged Dockerfile), image id `sha256:b019ee27bf0ed6788e73b14df2ad3104138dcd3ca4a8602c5fbdc43d511d9930`, created 2026-11-12T05:22:50Z. Local only, never pushed |
| Base | `python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b`. `docker buildx imagetools inspect` still resolves the tag to this digest, so **no newer base exists** to re-pin |
| OS / runtime | Debian 13.7, Python 3.12.16, firebase-admin 6.9.0, 87 dpkg packages |
| Scanner | Trivy **0.76.1** (pinned) through `scripts/security/security_scan.py --checks image`, with a **new empty cache**. Trivy DB updated **2026-11-12T01:03:48Z**. Scan started 2026-11-12T05:22:59Z |
| Exceptions / ignore file | none; `security/vulnerability-exceptions.toml` unchanged; no `--ignore-unfixed` |
| Result | **FAIL** (expected): 205 records = **HIGH 47, MEDIUM 74, LOW 65, UNKNOWN 19**; fixable 0; Python packages 0; secrets in layers 0 |
| Change since Cycle 4 (DB 2026-11-11) | +4 records, all UNKNOWN glibc: `libc6`/`libc-bin` CVE-2026-100290 and CVE-2026-115819. 0 removed, 0 changed |

### 5.2 By package (all `fixed: none`)

| Package | Version | HIGH | MED | LOW | UNK |
|---|---|---|---|---|---|
| util-linux family ×9 (`util-linux`, `bsdutils`, `mount`, `login`, `libblkid1`, `libmount1`, `libsmartcols1`, `libuuid1`, `liblastlog2-2`) | 2.41.5-0+deb13u1 | 4 each | 1 each | 1 each | 0 |
| libsqlite3-0 | 3.46.1-7+deb13u2 | 3 | 8 | 3 | 0 |
| libsystemd0, libudev1 | 257.13-1~deb13u1 | 1 each | 1 each | 5 each | 0 |
| perl-base | 5.40.1-6+deb13u1 | 1 | 2 | 1 | 0 |
| libacl1 | 2.3.2-2+b1 | 1 | 1 | 0 | 0 |
| ncurses ×4 (`libncursesw6`, `libtinfo6`, `ncurses-base`, `ncurses-bin`) | 6.5+20250216-2 | 1 each | 0 | 1 each | 0 |
| libc6, libc-bin | 2.41-12+deb13u4 | 0 | 14 each | 8 each | 2 each |
| gcc-14-base, libgcc-s1, libstdc++6 | 14.2.0-19 | 0 | 5 each | 1 each | 0 |
| openssl, libssl3t64, openssl-provider-legacy | 3.5.7-1~deb13u3 | 0 | 0 | 0 | 5 each |
| tar | 1.35+dfsg-3.1 | 0 | 3 | 2 | 0 |
| others (coreutils, login.defs, passwd, dash, apt, libapt-pkg7.0, bash, diffutils, libattr1, libbz2-1.0, libpam ×4, sysvinit-utils) | — | 0 | 6 | 17 | 0 |

The **11 distinct HIGH advisories** are unchanged from Cycle 4:
- util-linux family: CVE-2026-76642, -78408, -78409, -78410
- sqlite: CVE-2026-119373, -119374, -119379
- systemd: CVE-2026-16742
- acl: CVE-2026-54369
- ncurses: CVE-2025-69720
- perl: CVE-2026-9538

Each is described individually in `docs/cycle4_r5_image_review.md` §3.

### 5.3 Available fixes and safe upgrades

- **None.** In a throwaway container, `apt-get update && apt list --upgradable` against the image's suites (trixie, trixie-updates, trixie-security) lists **nothing**. `apt-cache policy` shows candidate = installed for every HIGH-affected package and for libc6 and openssl.
- There is no Debian package that can be safely upgraded today, and no newer base digest.

### 5.4 Setuid/setgid and unnecessary packages

- **setuid root:** `su`, `mount`, `umount`, `newgrp`, `passwd`, `gpasswd`, `chfn`, `chsh`.
- **setgid shadow:** `unix_chkpwd`, `expiry`, `chage`.
- The container runs as uid 10001 and never needs any of them.
- **Removal simulations** (`apt-get -s`):
  - `mount` and `libncursesw6`: each removes only itself.
  - `login` and `apt`: removal triggers apt's "essential packages will be removed" warning.
  - `libsqlite3-0`: a runtime dependency (Python `_sqlite3` → `libsqlite3.so.0`).
- Proposals are in D9 (§3). **None was applied:** no change was approved, so no remediated image was built.

### 5.5 Image runtime check

`SKIP_BUILD=1 IMAGE=ecohomely-api:c5 bash scripts/ci/docker_smoke.sh` → **RESULT OK, 0 failures**. The one warning is the image's Python 3.12.16 against the CI pin of 3.12.4, a base image left unchanged by design.

The smoke test checked:
- `/app` holds only the app
- no `.env`, keys, tests or docs in the image, and no credential variables
- `/health` 200
- `/ready` 503 before migration
- `alembic upgrade head` inside the image
- `/ready` 200 after migration
- uid 10001
- the Docker HEALTHCHECK reports healthy
- no database password in the logs

`python -m app.scheduler --help` also works inside the image.

## 6. Staging infrastructure readiness

Legend: ✅ ready in code/docs · ⚠️ partial · ❌ missing (Owner / external).

| Area | Item | State | Notes |
|---|---|---|---|
| Backend | Staging PostgreSQL | ❌ | Not provisioned. The runbook specifies Azure Flexible Server with TLS, PITR and a restricted network. The app refuses non-TLS URLs in production ✅ |
| | Environment variables | ⚠️ | `staging_runbook.md` §2 lists the base set but **predates the Instant cycles**. Missing: all `INSTANT_*` flags, `INSTANT_OTP_PEPPER`, `PAYMENT_PROVIDER`/`RAZORPAY_*`, `NOTIFICATION_PROVIDER=fcm` + `FCM_CREDENTIALS_FILE`, `SCHEDULER_*`, `INSTANT_ALERT_*`, `API_DOCS_ENABLED`, `HSTS_MAX_AGE_SECONDS`, `DEPLOYMENT_ENV`. Needs an update (§10) |
| | Secrets management | ⚠️ | The design is Key Vault plus a managed identity, where `DATABASE_URL` is the only secret. Cycle 2–4 add secrets: `INSTANT_OTP_PEPPER`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` and the **FCM service-account file**, which is mounted as a file. These must be added to the design. Settings use `SecretStr` and `hide_input_in_errors` ✅ |
| | Migrations | ✅ | Offline SQL review, then a job running `alembic upgrade head` before the API revision. Drift and offline checks pass at head 0026. Downgrades are guarded |
| | Scheduler hosting | ❌ | No host exists (D7). The image includes the CLI. `expire-unpaid`, `cleanup-raw` and `integrity-check` are also unscheduled |
| | Health checks | ✅ | `/health` (liveness, database), `/ready` (schema, auth, storage, evidence) and the Docker HEALTHCHECK, verified today |
| | Logging and monitoring | ⚠️ | Plain-text logs (`logging.basicConfig`), **no request/correlation IDs**, no JSON. The runbook §8 signal table exists, but nothing is wired. Scheduler monitoring exists in-app (`/operations/scheduler`, `scheduler_stale`/`failing` alerts) |
| | CI | ❌ | Workflows exist in all 4 repos (backend: tests, migration and config gates, image smoke), but are **untracked, with no remote**. Never run |
| Firebase | Staging project | ❌ | `ecohomely-staging` (customer code expects this id) does not exist yet. Only `ecohomely-dev` is configured |
| | Customer config | ⚠️ | Flavours dev/staging/prod (`com.ecohomely.ecohomely_customer` / `com.ecohomely.customer.staging` / `com.ecohomely.customer`). The staging/prod `google-services.json` files are missing, and the Dart options are fail-closed placeholders (the build stops with a clear message) ✅ |
| | Worker config | ⚠️ | Firebase options come from dart-defines (`ECOHOMELY_FIREBASE_API_KEY`, `_APP_ID`, `_PROJECT_ID`, `_MESSAGING_SENDER_ID`). There are **no flavours**, so staging and prod share one Android id, `com.ecohomely.ecohomely_worker`; they cannot be installed side by side, and one Firebase Android app registration covers all environments |
| | FCM service account | ❌ | Needed for `NOTIFICATION_PROVIDER=fcm` (backend). Never present |
| | Android identifiers / SHA | ⚠️ | Ids are known (above). The release SHA-1/SHA-256 for Firebase phone auth need the **upload/app-signing keys**, which don't exist (`key.properties` is missing in both apps) |
| | APNs / iOS | ❌ | No APNs key. **Neither iOS project has a push entitlement** (`aps-environment`) or the `remote-notification` background mode, so iOS push cannot work yet. The customer iOS app has no staging bundle id. No `GoogleService-Info.plist` exists for staging or prod |
| Admin | Entra authentication | ⚠️ | MSAL (`@azure/msal-browser` 5.22.0) is implemented. It needs `VITE_STAFF_AUTH=entra`, `VITE_ENTRA_CLIENT_ID`, `VITE_ENTRA_TENANT_ID`, `VITE_ENTRA_API_SCOPE`, `VITE_ENTRA_REDIRECT_URI`, `VITE_API_ORIGIN`. Dev auth with Entra is refused ✅. **No staging app registrations exist** |
| | Staging configuration | ⚠️ | The Dockerfile takes `VITE_*` build args (default: Entra on, dev auth off) and excludes `.env*` ✅. The local `.env` has dev auth on (development only) |
| | Staff permissions | ⚠️ | Two roles, `operations` and `quality_reviewer`, granted through `app.staff.cli`. **Revoking a role deletes the grant without an audit record** (D4). Member deactivation is a safe flag |
| Infra | HTTPS | ⚠️ | API: HSTS setting available, `https`-only CORS in production, Container Apps HTTPS ingress planned. Customer app refuses non-https in release ✅. **The worker app has no explicit https rule** (platform cleartext defaults still block http) |
| | Domain and certificates | ❌ | No domain or certificate. The runbook §10 lists custom domains as open |
| | Database backups | ❌ | PITR is planned; retention and restore drills are an open Owner decision (runbook §10) |
| | Monitoring / alerting | ❌ | Log Analytics is planned. No alert rules, no on-call destination (D6) |

## 7. External credentials and resources required (none present; none created)

| # | Item | Used by | Needed for |
|---|---|---|---|
| 1 | Azure subscription + resource group with a budget alert | all | everything below (charges need Owner approval) |
| 2 | Azure PostgreSQL Flexible Server (staging) + Key Vault entry for `DATABASE_URL` | backend, migration job, scheduler | staging database |
| 3 | Container registry + Container Apps environment + user-assigned managed identity | backend API, scheduler, jobs | hosting |
| 4 | Evidence storage account (`deploy/azure/provision_evidence_staging.sh`, dry-run by default) | backend | `EVIDENCE_STORAGE_REQUIRED=true` (production rule) |
| 5 | Firebase project `ecohomely-staging`: Phone Auth enabled, Android + iOS apps registered (customer `com.ecohomely.customer.staging`; worker id per D-flavour decision), API keys restricted | customer, worker, backend token verification | sign-in on staging |
| 6 | `google-services.json` (staging, prod) and `GoogleService-Info.plist` (staging, prod) | customer (worker uses dart-defines) | release builds |
| 7 | Firebase Cloud Messaging service account (JSON key, as a mounted secret) | backend `FCM_CREDENTIALS_FILE` | real push |
| 8 | APNs authentication key (.p8) + Apple Developer team, iOS push capability | both apps (iOS) | iOS push |
| 9 | Android upload keystores (`key.properties`) for both apps + their SHA-1/SHA-256 in Firebase | both apps | signed release builds, Firebase phone auth |
| 10 | Microsoft Entra app registrations (API + SPA, staging), tenant id, scope; staff object ids for grants | admin, backend | Ops / Quality sign-in |
| 11 | Razorpay **test-mode** key id, key secret, webhook secret | backend, customer | payment end-to-end tests in test mode (live collection stays off) |
| 12 | `INSTANT_OTP_PEPPER` (random secret, Key Vault) | backend | OTP in `APP_ENV=production` |
| 13 | Out-of-hours channel provider credentials (per D6) | backend notifier (to be built) | real escalation |
| 14 | Domain names + TLS certificates (API, admin) | infra | HTTPS staging URLs |
| 15 | Git remotes + CI runner access (incl. read access to the client repos for the contract gate) | all | CI |
| 16 | `INCIDENT_OPERATIONS_CONTACT_PHONE` real number | backend | incident flow |

## 8. Staging integration test plan

**Preconditions:**
- §6 resources exist.
- Staging runs `APP_ENV=production` rules with its own resources.
- Test accounts and test jobs only, named `C5-TEST-*`.

**Flags on:** pricing *only once real prices exist* (otherwise refused), OTP, notifications (`fcm`), extra work, auto-dispatch, onboarding, alerts, activation, scheduler, alert acknowledgements.

**Real payment collection stays disabled:**
- `INSTANT_PAYMENTS_ENABLED=false`, or Razorpay **test mode** only, and only if the Owner approves testing payments.
- Extra work stays `not_collected`.
- Escalation stays off (production refuses it) until D6.

**Entry gate:**
1. Smoke tests 1–7 of `staging_runbook.md` §6.
2. The release gate: the full suite with `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`.
3. Image scan reviewed (no exceptions).

| # | Test | Steps | Expected / evidence |
|---|---|---|---|
| 1 | Customer Firebase auth | Real phone (test number in Firebase) → OTP → `POST /customer/session` → profile | 201/200; the token's `aud` = staging project; wrong project → 401; emulator refused |
| 2 | Worker Firebase auth | (a) unlinked phone → `worker_not_linked` → Apply (applicant session kept); (b) Ops link/approval → inactive → `worker_inactive` screen; (c) activation → `/worker/me` 200 | each state shown in-app; one UID ↔ one worker; duplicate refused |
| 3 | Admin Entra auth | Entra sign-in (operations user; quality_reviewer user; user with no grant) | `/staff/me` lists granted roles only; no grant → 403; dev sign-in absent from the build |
| 4 | Customer push | Register device after sign-in; force a token refresh (reinstall); booking update; tap | device row per token; `notification_deliveries.outcome=sent` (not simulated); deep link opens `/bookings/{id}`; device deleted at sign-out → next update `no_device`. Android 13+: permission prompt; deny → no push, feed still works |
| 5 | Worker push | Available worker; offer created | `offer_new` arrives with high priority while backgrounded/killed; tap opens `/offers/{id}`; expiry sends `offer_expired` → `/offers` |
| 6 | Booking creation | Customer books a cleaning package (service area) | 201; territory auto/Ops; Ops validate |
| 7 | Automatic dispatch | Scheduler running (D7 host) | offer within one dispatch interval; `dispatch_attempts` recorded; no-candidate job → high alert on board |
| 8 | Worker acceptance | Accept within TTL; another offer allowed to lapse | assigned; lapse → expired by scheduler, job reopened and re-offered (≤ 5 attempts) |
| 9 | OTP verification | Start code (customer issues, worker enters) → confirm-scope; wrong code ×5 → locked; completion code before evidence | `otp_required` without code; lock after 5; codes stored only as HMAC |
| 10 | Service completion | Checklist → evidence upload (real Azure Blob) → submission → customer confirmation → Quality review | evidence `verified`; placeholder refused 422; signed reads audited |
| 11 | Extra-work approval | Worker proposes (amount + GST, ≤ cap) → customer approves; second proposal → decline | pushes both ways; audit rows; **`charge_status=not_collected`**, no provider call |
| 12 | Admin operational monitoring | Alert board, acknowledgement with note, delivery view, scheduler page, activation page | ack 201/200; no token on any page; stale/failing scheduler visible |
| 13 | Scheduler outage recovery | (a) stop the scheduler replica 3× interval + 60 s → `scheduler_stale` high alert; (b) restart → heartbeats resume; (c) database failover/restart → the scheduler survives with backoff and resumes; (d) kill during a task → lease blocks ≤ 15 min (or approved TTL), no double run | heartbeats, alerts and logs recorded; no duplicate offers or notifications |

Exit criteria:
- All 13 pass, with evidence (screenshots, request ids, database rows).
- No 5xx during the runs, and no secrets in the logs.
- The Owner signs off before any production planning.

## 9. Remaining blockers

**Owner decisions:**
- D1–D9 (§3)
- the earlier open decisions A–I (`platform_readiness_and_open_decisions.md`)
- final prices and GST (Cycle 2 decision 7)
- enabling Bathroom Cleaning (decision 6)

**External credentials:** §7 items 1–16.

**Engineering findings from this audit (fixes are small, but each changes behaviour or policy, so each is held for an Owner instruction):**
1. The customer release verifier fails on `c2dm.permission.RECEIVE` (needs the D1 list), and the worker app has no release verifier.
2. Worker `allowBackup` defaults to true (the customer app has an approved `false`).
3. The worker app has no explicit `https`-only API URL rule for release builds.
4. The worker app has no environment flavours: one Android id for every environment. Its iOS and Android ids differ.
5. iOS push is not configured in either app (entitlement and background mode), and the customer app has no iOS staging bundle id.
6. Staff role revocation is a hard delete, with no audit record.
7. No request IDs and no structured logs.
8. `staging_runbook.md` predates Cycles 1–4 (flags, secrets, scheduler, FCM).
9. The scheduler and the `expire-unpaid` / `cleanup-raw` / `integrity-check` jobs are unscheduled.

**Source control:**
- No remotes, CI has never run, and almost everything is uncommitted.
- That is the largest operational risk: one disk failure loses Cycles 1–4. The only backup is the 2026-10-10 baseline on the same disk.

## 10. Recommended next actions (in order; each needs Owner approval where marked)

1. **(Owner)** Create the git remotes and approve a reviewed first commit per repository, using the Phase 2.10 publication preparation re-run on today's tree (Gitleaks scan, commit manifest). Then let CI run. *Highest priority: it protects all work done so far.*
2. **(Owner)** Decide D1, D7 and D9 first. They gate a releasable app, a working staging environment and the image remediation. Then D4, D5, D2/D3, D6 and D8.
3. **(Owner)** Approve the Azure staging budget and create the resources in §7 items 1–5, 10, 12 and 14, following `staging_runbook.md`.
4. **(Owner, with engineering support)** Create the Firebase staging project and app registrations, the FCM service account, the APNs key and the Android upload keys (§7 items 5–9).
5. **(Engineering, after an Owner instruction)** Small, isolated changes:
   - extend the customer verifier and add a worker verifier with the approved D1 list
   - worker `allowBackup=false`
   - a worker `https` rule
   - worker flavours (if the Owner wants side-by-side installs)
   - the iOS push entitlement and background mode
   - an audited role revocation
   - request IDs and JSON logs
   - an updated staging runbook with the Instant configuration and secrets
   - the D9 image remediation with build guards, rescan and full verification
6. **(Engineering)** Build the out-of-hours `AlertNotifier` for the chosen channel (D6), and the scheduler and job deployment definitions (D7). Infrastructure-as-code stays dry-run until approved.
7. **(Both)** Run the §8 staging test plan. Re-run the release verifier on real signed staging artefacts, then hold an Owner review before any production step.

## Appendix: evidence locations (outside the repositories; session scratch)

- Worker release APK: `ecohomely_worker/build/app/outputs/flutter-apk/app-release.apk` (git-ignored). Merger report: `build/app/outputs/logs/manifest-merger-release-report.txt`.
- Customer release merges:
  - `ecohomely_customer/build/app/intermediates/merged_manifests/{staging,prod}Release/…/AndroidManifest.xml`
  - `build/app/outputs/logs/manifest-merger-{staging,prod}-release-report.txt` (git-ignored)
- Scan reports (`image.trivy.json`, `image.findings.json`, `SECURITY_REPORT.md`, `summary.json`), the container checks, the removal simulation and the smoke log are in the session scratch folder `c5/`.
- Commands used:
  - `aapt2 dump permissions|badging|xmltree` (build-tools 36.0.0)
  - `apksigner verify --print-certs`
  - `gradlew :app:processStagingReleaseManifest :app:processProdReleaseManifest`
  - `security_scan.py --checks image --image ecohomely-api:c5` (new cache)
  - `docker run --rm … apt list --upgradable / find -perm / apt-get -s remove`
  - `docker_smoke.sh` with `SKIP_BUILD=1`
