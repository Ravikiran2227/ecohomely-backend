# Phase 2.10C — Git secret protection and initial-commit safety

> **Nothing was created, staged, committed, pushed, reset, cleaned or
> stashed.** No repository, remote or credential was created.
> - No secret value appears in this document, in any command output kept
>   for it, or in the terminal. Every check reported only file, line,
>   category, length and classification.
> - No credential was rotated, used or sent anywhere.
> - The intentionally deleted Worker file
>   (`android/…/com/example/ecohomely_worker/MainActivity.kt`) is preserved
>   as a deletion.
> - `dashbord/dashbord` was not touched.
> - **Not production-ready.**

Changes made in this phase:
- the two `.gitignore` files (§2);
- this document.

## 1. Management `.codex/config.toml`

| Check | Result |
| --- | --- |
| Structure | One `[mcp_servers.stitch]` entry: an HTTPS `url` on a `googleapis.com` host, and an `http_headers.X-Goog-Api-Key` field |
| Key field (shape only; value never printed) | 53 characters, high entropy, no placeholder markers (`your`, `xxx`, `<…>`, `${…}`, `example`, `test`, …) → **appears to be a real credential**, not a placeholder |
| In git history | **No.** `git log --all -- .codex` → 0 commits |
| Tracked | No (untracked) |
| Ignored before this phase | **No.** A bulk `git add -A` would have published it |
| After this phase | **Ignored** (`.gitignore:11 .codex/`); absent from `git status`; file still present (171 bytes, not deleted or modified) |

**Recommendation (owner action):**
- Because the value looks real and has been stored in plain text in a
  working copy that will be pushed, **rotate the key through its provider**
  (Google Cloud / the Stitch MCP service) and keep the new one outside
  repository folders: a user-level config, environment variable or
  credential store.
- Restrict the key to the APIs it needs.
- It has never left this machine through git, so rotation is precautionary,
  not incident response.
- The key was not used, tested or sent anywhere in this phase.

## 2. Ignore rules (applied)

Only the protections proposed in Phase 2.10B were added. Before applying
them, every tracked and untracked (non-ignored) file in both repositories was
tested against each new pattern.
- **The only existing file any new pattern matches is `.codex/config.toml`**
  (the intended target).
- No source file, migration, test, lockfile, contract fixture or workflow is
  hidden.
- Both files remain LF, ASCII, and only appended to.

**Management `.gitignore`** (appended):

```
.codex/                  # local AI-agent / tool configuration (may hold API credentials)
.env.*                   # environment files other than the example …
!.env.example            # … which stays committed
*.log
coverage/
```

**Backend `.gitignore`** (appended):

```
.env.*
!.env.example
*.db
*.sqlite
*.sqlite3
*.log
.coverage
htmlcov/
*.jks
*.keystore
*.pem
```

**Verification:**
- `git check-ignore -v .codex/config.toml` → `.gitignore:11:.codex/`;
- `git check-ignore -v --no-index .env.example` → the negation rule
  (`!.env.example`, still not ignored);
- a `git status --porcelain -uall` diff before/after in all four
  repositories:
  - Backend: `+ M .gitignore` only;
  - Management: `+ M .gitignore`, `- ?? .codex/config.toml` only;
  - Customer and Worker: no change.

Not changed:
- **Customer / Worker `.gitignore`:** they already cover build output, tool
  state and signing material (`android/.gitignore`: `key.properties`, `*.jks`,
  `*.keystore`). The optional `GoogleService-Info.plist` rule waits for
  decision D4.

## 3. Secret scan

**Tools:**
- No dedicated scanner is installed (gitleaks, trufflehog, detect-secrets,
  ggshield and git-secrets were all absent; none was installed).
- The scan used the installed Python with a redacting rule set written for
  this phase (a script in the session's scratch directory, not added to any
  repository).
- **Rules:** private-key blocks, Google API keys, `X-Goog-Api-Key`, AWS,
  GitHub, Slack and Stripe tokens, Azure `AccountKey`, SAS `sig=`, JWTs, URLs
  with embedded passwords, and `password` / `secret` / `token` / `api_key`
  assignments.
- **Classification:** placeholder / local / test / low-entropy / suspected
  real.

**Scope:**
- every tracked and untracked (non-ignored) text file: Backend 447, Customer
  262, Worker 678, Management 158;
- the ignored sensitive local files (`.env`, `.codex/`, `local.properties`,
  key material);
- **all git history** (`git log --all -p`) for the high-signal categories.

### 3.1 Findings needing attention

| # | Location | Category | Classification | In history | Remediation |
| --- | --- | --- | --- | --- | --- |
| S1 | Management `.codex/config.toml:5` (ignored, untracked) | API-key header | **Suspected real** | No | Now ignored; **rotate** through the provider (§1); keep outside the repository |
| S2 | Customer `lib/firebase_options.dart:50, :60, :68` (tracked) | Google API key (FlutterFire client config: 3 platform entries) | Real **public client identifier** (Firebase design: shipped inside the app) | Yes (baseline commit) | Not a secret. **Verify the key restrictions** in Google Cloud (Android package + SHA-1/256, iOS bundle id, allowed APIs). Expect a GitHub secret-scanning alert if that feature is on. Moving to a separate staging/production project is decision D4 |
| S3 | Customer `android/app/google-services.json:18` (tracked) | Google API key (Android client config) | Same as S2 | Yes (baseline commit) | Same as S2 |

### 3.2 Reviewed and dismissed (no credential)

| Location | Why it matched | Classification |
| --- | --- | --- |
| Backend `.env:7` (ignored) | URL with password | Local/placeholder (local development database) |
| Backend `tests/test_http_integration.py:71`, `tests/test_readiness.py:27` | `SECRET = "<13 chars>"` | **Test canary.** The tests assert it never appears in responses or logs |
| Backend `tests/test_config.py:37`, `tests/test_customer_auth_mode_boundary.py:95` | URL with password | Test values: one-character dummy passwords on fake hosts |
| Backend: 90 further matches (`.env.example`, test fakes, `e2e` throwaway service credentials, `unused` placeholders) | various | Placeholder/local |
| Worker `test/features/auth/firebase_sign_in_test.dart:36–37` and 8 more test lines | token literals | Test values: word-like fake tokens or references to test constants |
| Worker `lib/main.dart:34`, `lib/core/backend/backend_config.dart:128`, `worker_api_client.dart:28`, `firebase_phone_auth_gateway.dart:56`, `remote_auth_repository.dart:32` | `apiKey:` / `token =` assignments | **Code, not values.** Identifiers such as `options.apiKey`, `refreshToken`, `devToken`; 0 string literals |
| Customer `lib/app/app.dart:94`, `customer_api_client.dart:40`, `firebase_phone_auth_gateway.dart:56` | same | Code identifiers |
| Management `app/session/session.tsx:115, :142` | `token =` | Code identifiers (`useRef<string \| null>`, `entraMode`) |
| `.env.example` (Backend, Management) | assignments | Placeholders/local values only |

**History scan:**
- Backend (2 commits), Worker (1), Management (2): **no findings**.
- Customer (1 commit): only S2/S3 (4 added lines, the Firebase client keys).
- Nothing was removed and no history was rewritten.

**Limitation:** a regex scan cannot prove absence. Before the first push,
run a dedicated scanner (e.g. gitleaks) once its installation is approved
(§7). After the push, enable GitHub secret scanning with push protection
where the plan allows.

## 4. Git safety per repository (after this phase)

| | Backend | Customer App | Worker App | Management App |
| --- | --- | --- | --- | --- |
| Branch @ HEAD | `main` @ `b369f1b5a9d2` | `main` @ `8269740fcd49` | `main` @ `bf907116056e` | `master` @ `72ee887c9ada` |
| Remotes | none | none | none | none |
| Staged | 0 | 0 | 0 | 0 |
| Modified / deleted / untracked | 48 / 0 / 260 | 27 / 0 / 100 | 53 / **1** / 122 | 44 / 0 / 70 |
| Ignored sensitive files present | `.env` | `android/local.properties` | `android/local.properties` | `.env`, `.codex/config.toml` |
| Initial-commit candidates | 308 | 127 | 176 | 114 |

Count changes since 2.10B:
- Backend M +1 (`.gitignore`), ?? +1 (this document);
- Management M +1 (`.gitignore`), ?? −1 (`.codex/config.toml` now ignored).

## 5. Commit rules

- **Explicit paths only:** never `git add -A`, `git add .` or
  `git commit -a`. Dry-run each group with `git add -n -- <paths>`, then
  review `git diff --cached --stat` and `git diff --cached` before each
  commit.
- **One logical group per commit** (§6). No catch-all commit.
- **Shared files cannot be split by hunk safely here.** Interactive staging
  is not used, and many modified files (e.g. `app/main.py`,
  `tests/conftest.py`, `lib/main.dart`) carry changes from several phases.
  Each file is assigned to the group of its main purpose and committed whole.
  So **intermediate commits may not pass the test suite on their own**; only
  the final state was validated (2.10: backend 2572 passed; Worker 1041;
  Customer 332; Management 558).
- **Order:** application groups first, then contract fixtures, then
  documentation, **then CI files last**. The first push triggers CI only on
  the final head, which has every file the workflows depend on.
- **Commit together** the Worker deletion and its replacement (group W3), and
  each migration with the code that needs it.
- **Must remain local (never commit):**
  - `.env`, `.env.*` (except `.env.example`);
  - `.codex/`;
  - `android/key.properties`, `*.jks`, `*.keystore`, `*.pem`;
  - `android/local.properties`;
  - `.venv/`, `node_modules/`, `build/`, `.dart_tool/`, `.react-router/`;
  - `__pycache__/`, `.pytest_cache/`;
  - IDE files (`.idea/`, `*.iml`);
  - local databases, logs and coverage output.
  
  All are now covered by ignore rules.

## 6. Proposed commit manifest (every changed file, each in exactly one group)

Generated from `git status --porcelain -uall` by rules. All 725 files are
assigned and **none is unclassified**. `M` = modified, `D` = deleted,
`??` = untracked. Groups marked "review" need owner judgement before
committing (dependencies, platform configuration, tracked Firebase config).

**Suggested order:**
- Backend: B0, B2–B11, B13, B12, B14, B1.
- Customer: C3–C8, C2, C1.
- Worker: W3, W4–W8, W2, W9, W1.
- Management: M0, M2, M4–M7, M3, M1.

### Backend - 308 files, 308 assigned (each exactly once)

| Group | Files | Contents |
| --- | --- | --- |
| B0 Ignore rules (Phase 2.10C) | 1 (1 M) | .gitignore |
| B1 CI, container and dependency pinning (2.5E, 2.9A, 2.9D, 2.9F, 2.10) | 5 (1 M, 4 ??) | requirements.txt; .dockerignore; .github/workflows/ci.yml; Dockerfile; constraints.txt |
| B2 Packages and checklists (2.x packages) | 8 (1 M, 7 ??) | app/jobs/checklist_catalog.py; alembic/versions/0014_job_package_fields.py; app/packages/__init__.py; app/packages/catalog.py; docs/bathroom_cleaning_packages.md; tests/test_job_package_migration.py; tests/test_package_catalog.py; tests/test_package_checklists.py |
| B3 Production identity: worker/staff/customer auth (2.1-2.3A) | 18 (2 M, 16 ??) | app/auth/dependencies.py; tests/test_customer_auth_mode_boundary.py; alembic/versions/0015_worker_and_staff_identity.py; app/api/production_routes.py; app/auth/entra.py; app/auth/worker_identity.py; app/staff/__init__.py; app/staff/cli.py; ... (+10 more) |
| B4 Re-clean workflow (2.4) | 12 (12 ??) | alembic/versions/0016_re_clean_follow_up.py; app/reclean/__init__.py; app/reclean/chain.py; app/reclean/dependencies.py; app/reclean/evidence.py; app/reclean/operations_router.py; app/reclean/service.py; docs/phase2_4b_reclean_business_rules.md; tests/test_e2e_re_clean_production.py; tests/test_re_clean_migration.py; tests/test_re_clean_production.py; tests/test_re_clean_workflow.py |
| B5 Evidence storage and lifecycle (2.5) | 34 (34 ??) | alembic/versions/0017_evidence_storage.py; alembic/versions/0018_evidence_raw_lifecycle.py; app/evidence/__init__.py; app/evidence/azure_blob.py; app/evidence/dependencies.py; app/evidence/lifecycle.py; app/evidence/models.py; app/evidence/ops.py; ... (+26 more) |
| B6 Maintenance operations (2.6-2.7) | 10 (10 ??) | alembic/versions/0019_evidence_access_denials_and_maintenance_locks.py; alembic/versions/0020_maintenance_cursors.py; app/maintenance/__init__.py; app/maintenance/cursor.py; app/maintenance/lock.py; app/maintenance/models.py; docs/phase2_6_backend_workflow_completion.md; docs/phase2_7_maintenance_operations.md; tests/test_integrity_resume.py; tests/test_maintenance_runs.py |
| B7 Incidents MVP (2.8C) | 10 (10 ??) | alembic/versions/0021_incidents.py; app/incidents/__init__.py; app/incidents/models.py; app/incidents/router.py; app/incidents/schemas.py; app/incidents/service.py; docs/phase2_8c_incident_management_mvp.md; tests/test_incident_scope_boundaries.py; tests/test_incidents.py; tests/test_incidents_migration.py |
| B8 Scope changes MVP (2.8D) | 9 (9 ??) | alembic/versions/0022_scope_changes.py; app/scope_changes/__init__.py; app/scope_changes/models.py; app/scope_changes/router.py; app/scope_changes/schemas.py; app/scope_changes/service.py; docs/phase2_8d_scope_change_mvp.md; tests/test_scope_changes.py; tests/test_scope_changes_migration.py |
| B9 Quality review access (2.x) | 3 (3 ??) | app/quality/__init__.py; app/quality/router.py; tests/test_quality_review_access.py |
| B10 Customer booking and session (2.x customer) | 15 (13 M, 2 ??) | app/customers/booking_schemas.py; app/customers/customer_router.py; app/customers/projection.py; app/customers/router.py; app/customers/schemas.py; app/customers/service.py; app/customers/session_service.py; app/dev/decisions_router.py; ... (+7 more) |
| B11 Production safety, readiness, HTTP and DB reliability (2.9A, 2.9C, 2.9F) | 25 (14 M, 11 ??) | alembic/env.py; app/api/health.py; app/api/v1/router.py; app/auth/dev_actors.py; app/core/config.py; app/db/models.py; app/db/session.py; app/main.py; ... (+17 more) |
| B12 Cross-repository contract fixtures and gate (1, 2.10) | 127 (127 ??) | tests/contract/__init__.py; tests/contract/export.py; tests/contract/fixtures/customer.catalog.response.json; tests/contract/fixtures/customer.completion_decidable.response.json; tests/contract/fixtures/customer.completion_declined.response.json; tests/contract/fixtures/customer.completion_none.response.json; tests/contract/fixtures/customer.confirmation.request.json; tests/contract/fixtures/customer.confirmation.response.json; ... (+119 more) |
| B13 Jobs, workers and dispatch updates | 16 (14 M, 2 ??) | app/jobs/completion.py; app/jobs/completion_models.py; app/jobs/completion_schemas.py; app/jobs/events.py; app/jobs/models.py; app/jobs/operations_router.py; app/jobs/router.py; app/jobs/schemas.py; ... (+8 more) |
| B14 Documentation: phase reports, decisions, setup | 15 (2 M, 13 ??) | .env.example; README.md; docs/phase1_integration_testing.md; docs/phase2_10_ci_validation_and_security_review.md; docs/phase2_10b_github_actions_setup_plan.md; docs/phase2_2_status_and_quality_gaps.md; docs/phase2_8a_worker_earnings_ledger_proposal.md; docs/phase2_8b_incident_scope_change_decisions.md; ... (+7 more) |

### Customer App - 127 files, 127 assigned (each exactly once)

| Group | Files | Contents |
| --- | --- | --- |
| C1 CI workflow | 1 (1 ??) | .github/workflows/ci.yml |
| C2 Contract tests and fixtures (required by CI) | 32 (32 ??) | test/contract/api_contract_test.dart; test/contract/fixtures/customer.catalog.response.json; test/contract/fixtures/customer.completion_decidable.response.json; test/contract/fixtures/customer.completion_declined.response.json; test/contract/fixtures/customer.completion_none.response.json; test/contract/fixtures/customer.confirmation.request.json; test/contract/fixtures/customer.confirmation.response.json; test/contract/fixtures/customer.create_job.request.json; ... (+24 more) |
| C3 Design system: theme, widgets, assets | 54 (2 M, 52 ??) | lib/core/theme/app_colors.dart; lib/core/theme/app_theme.dart; assets/fonts/manrope/OFL.txt; assets/fonts/manrope/manrope-bold.ttf; assets/fonts/manrope/manrope-extrabold.ttf; assets/fonts/manrope/manrope-regular.ttf; assets/fonts/manrope/manrope-semibold.ttf; assets/icons/account.svg; ... (+46 more) |
| C4 Release safety and backend config (2.7.1, 2.9F) | 4 (3 M, 1 ??) | lib/app/app.dart; lib/core/backend/backend_config.dart; lib/main.dart; test/core/backend/release_build_config_test.dart |
| C5 Auth and Firebase phone sign-in | 4 (4 M) | lib/features/auth/presentation/screens/auth_gate.dart; lib/features/auth/presentation/screens/phone_sign_in_screen.dart; test/features/auth/phone_auth_test.dart; test/features/auth/session_lifecycle_test.dart |
| C6 Booking flows and screens | 27 (14 M, 13 ??) | lib/core/routing/app_router.dart; lib/core/routing/app_routes.dart; lib/features/bookings/data/models/booking_projection.dart; lib/features/bookings/presentation/screens/booking_detail_screen.dart; lib/features/bookings/presentation/screens/my_bookings_screen.dart; lib/features/bookings/presentation/widgets/booking_card.dart; lib/features/bookings/presentation/widgets/booking_completion_section.dart; lib/features/new_booking/presentation/screens/new_booking_screen.dart; ... (+19 more) |
| C7 Opt-in live backend test (2.9C) | 1 (1 ??) | test/live_backend/live_backend_test.dart |
| C8 Platform and dependency configuration (review) | 4 (4 M) | android/app/build.gradle.kts; android/app/src/main/AndroidManifest.xml; pubspec.lock; pubspec.yaml |

### Worker App - 176 files, 176 assigned (each exactly once)

| Group | Files | Contents |
| --- | --- | --- |
| W1 CI workflow | 1 (1 ??) | .github/workflows/ci.yml |
| W2 Contract tests and fixtures (required by CI) | 79 (79 ??) | test/contract/api_contract_test.dart; test/contract/evidence_upload_contract_test.dart; test/contract/fixtures/error.conflict.request.json; test/contract/fixtures/error.conflict.response.json; test/contract/fixtures/error.conflict_validation_failures.response.json; test/contract/fixtures/error.forbidden.response.json; test/contract/fixtures/error.name_required.request.json; test/contract/fixtures/error.name_required.response.json; ... (+71 more) |
| W3 App id move: MainActivity com.example -> com.ecohomely (deletion + addition together) | 2 (1 D, 1 ??) | android/app/src/main/kotlin/com/example/ecohomely_worker/MainActivity.kt; android/app/src/main/kotlin/com/ecohomely/ecohomely_worker/MainActivity.kt |
| W4 Release safety and backend config (2.7, 2.9F) | 8 (6 M, 2 ??) | lib/app/app.dart; lib/core/backend/backend_config.dart; lib/core/backend/repository_failure.dart; lib/core/backend/worker_api_client.dart; lib/main.dart; test/core/backend/backend_boundary_test.dart; test/core/backend/release_build_config_test.dart; test/core/backend/worker_not_linked_test.dart |
| W5 Evidence capture and upload (2.5D, 2.9D test fix) | 14 (1 M, 13 ??) | lib/features/jobs/data/repositories/remote_evidence_repository.dart; lib/features/jobs/data/repositories/evidence_submission_source.dart; lib/features/jobs/evidence_upload/evidence_camera.dart; lib/features/jobs/evidence_upload/evidence_upload_api.dart; lib/features/jobs/evidence_upload/evidence_upload_item.dart; lib/features/jobs/evidence_upload/evidence_upload_service.dart; lib/features/jobs/evidence_upload/pending_upload_store.dart; lib/features/jobs/evidence_upload/signed_upload_transport.dart; ... (+6 more) |
| W6 Auth, incidents, scope changes, jobs and other features | 57 (34 M, 23 ??) | lib/core/location/arrival_validator.dart; lib/features/auth/data/repositories/remote_auth_repository.dart; lib/features/auth/presentation/screens/login_screen.dart; lib/features/auth/state/auth_controller.dart; lib/features/auth/state/auth_state.dart; lib/features/auth/state/auth_status.dart; lib/features/dashboard/presentation/screens/dashboard_screen.dart; lib/features/dashboard/presentation/widgets/earnings_section.dart; ... (+49 more) |
| W7 Opt-in live backend test (2.9C) | 1 (1 ??) | test/live_backend/live_backend_test.dart |
| W8 Platform, generated registrants and dependency configuration (review) | 11 (11 M) | android/app/build.gradle.kts; android/app/src/main/AndroidManifest.xml; ios/Runner.xcodeproj/project.pbxproj; ios/Runner/Info.plist; linux/flutter/generated_plugin_registrant.cc; linux/flutter/generated_plugins.cmake; macos/Flutter/GeneratedPluginRegistrant.swift; pubspec.lock; pubspec.yaml; windows/flutter/generated_plugin_registrant.cc; windows/flutter/generated_plugins.cmake |
| W9 Documentation | 3 (1 M, 2 ??) | docs/worker_api_contract.md; docs/phase2_5e_device_test_checklist.md; docs/release_build_mock_data_proposal.md |

### Management App - 114 files, 114 assigned (each exactly once)

| Group | Files | Contents |
| --- | --- | --- |
| M0 Ignore rules (Phase 2.10C) | 1 (1 M) | .gitignore |
| M1 CI, container and formatting config (2.9A, 2.9F, 2.10) | 4 (2 M, 2 ??) | .dockerignore; Dockerfile; .github/workflows/ci.yml; .prettierignore |
| M2 Dependencies (React Router 7.18.4, Vite 8.3.4, MSAL; review) | 2 (2 M) | package-lock.json; package.json |
| M3 Contract tests and fixtures (required by CI) | 43 (43 ??) | tests/contract/api-contract.test.ts; tests/contract/fixture-types.ts; tests/contract/fixtures/error.conflict.request.json; tests/contract/fixtures/error.conflict.response.json; tests/contract/fixtures/error.conflict_validation_failures.response.json; tests/contract/fixtures/error.forbidden.response.json; tests/contract/fixtures/error.name_required.request.json; tests/contract/fixtures/error.name_required.response.json; ... (+35 more) |
| M4 Session, Entra sign-in and role gates | 12 (6 M, 6 ??) | app/api/client.ts; app/config.ts; app/session/session.tsx; tests/config.test.ts; tests/security.test.ts; tests/session-gate.test.tsx; app/session/RoleGate.tsx; app/session/entra.ts; tests/entra-quality.test.tsx; tests/operations-role-gates.test.tsx; tests/staff-realm.test.ts; tests/worker-sign-in.test.tsx |
| M5 Incidents, scope changes, quality and re-clean screens | 9 (9 ??) | app/incidents/api.ts; app/quality/api.ts; app/scopeChanges/RoleGate.tsx; app/scopeChanges/api.ts; app/workers/identity.ts; tests/incidents.test.tsx; tests/quality-evidence-photos.test.tsx; tests/re-clean.test.tsx; tests/scope-changes.test.tsx |
| M6 Jobs, offers, dispatch and overview | 41 (31 M, 10 ??) | app/jobs/SessionRequired.tsx; app/jobs/api.ts; app/jobs/dispatchContext.ts; app/jobs/dispatchJob.ts; app/jobs/intake.ts; app/navigation.ts; app/offers/api.ts; app/offers/offerExpiry.ts; ... (+33 more) |
| M7 Test config and examples | 2 (2 M) | .env.example; vitest.config.ts |

## 7. Unresolved risks

| Risk | Status / next action |
| --- | --- |
| `.codex` key looks real | Ignored now; **rotation recommended** (owner) |
| Firebase client keys in Customer history | Public by design; verify restrictions; secret-scanning alerts expected; D4 |
| Regex-only scan | Approve a dedicated scanner (e.g. gitleaks) for a pre-push scan of working trees and history |
| Intermediate commits not independently tested | Accept, or choose fewer, larger groups per repository (owner) |
| Phase provenance of shared files | Group = main purpose, not exact phase |
| No remotes; CI never run | Unchanged (2.10B §7 decisions) |
| Production blockers | Unchanged (2.10 §6–7): Azure (incl. untested failover and the R10 residual risks), Firebase, Entra, devices, production signing, owner decisions |

## 8. Proposed next step

1. **Owner:** rotate the `.codex` key; confirm the commit grouping and order
   (§6); decide the scanner (§7) and the 2.10B decisions (hosting, names,
   default branch, branch protection, contract-gate access).
2. **Then (with approval):** run the approved scanner over all four working
   trees and histories.
3. **Then:** stage group by group with explicit paths, review each diff and
   commit. Push only after all groups are committed. Watch the first CI runs
   and record their actual results.

Nothing in this list has been started.

**Not production-ready.**
