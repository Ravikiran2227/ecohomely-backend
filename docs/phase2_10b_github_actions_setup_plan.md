# Phase 2.10B — GitHub Actions setup plan (preparation only)

> **Nothing was created, staged, committed or pushed.** No GitHub repository,
> remote, token, key or secret was created.
> - No workflow, `.gitignore` or application file was changed in this phase.
>   The only new file is this document.
> - `dashbord/dashbord` was not touched.
> - **No CI service has run any workflow.**
> - **Not production-ready** (§9).

## 1. Repository inventory (2026-10-17)

| | Backend | Customer App | Worker App | Management App |
| --- | --- | --- | --- | --- |
| Path | `instant/ecohomely_backend` | `instant/customer/ecohomely_customer` | `instant/worker/ecohomely_worker` | `dashbord/ecohomely-admin` |
| Branch @ HEAD | `main` @ `b369f1b5a9d2` | `main` @ `8269740fcd49` | `main` @ `bf907116056e` | `master` @ `72ee887c9ada` |
| Commits | baseline + 1 | baseline | baseline | 2 |
| Files tracked at HEAD | 187 | 162 | 556 | 88 |
| Git remotes | **none** | **none** | **none** | **none** |
| Staged | 0 | 0 | 0 | 0 |
| Modified | 47 | 27 | 53 | 43 |
| Deleted | 0 | 0 | 1 (`android/…/com/example/ecohomely_worker/MainActivity.kt`, moved to `com/ecohomely/…`) | 0 |
| Untracked | 260 (incl. this document) | 100 | 122 | 71 |
| Workflow | `.github/workflows/ci.yml` (**untracked**) | same | same | same |
| `.gitignore` | tracked, 5 lines | tracked, 45 lines (+ `android/.gitignore`) | tracked, 45 lines (+ `android/.gitignore`) | tracked, 7 lines |

All modified, deleted and untracked files come from earlier phases (1 to
2.10). They are application, test, documentation and configuration work that
has never been committed. **They are not part of this task, and they are
preserved untouched.** Nothing was reset, cleaned, stashed or checked out.

### 1.1 Secret-handling protections found

| Item | Status |
| --- | --- |
| Backend `.env` | Present locally, **ignored** (`.gitignore: .env`) |
| Management `.env` | Present locally, **ignored** |
| Backend / Management `.env.example` | Tracked; every non-empty value is a local/test placeholder (checked by key, values not printed) |
| Android signing (`key.properties`, `*.jks`, `*.keystore`) | Ignored by `android/.gitignore` in both Flutter apps; **none exists** locally |
| `android/local.properties`, `.dart_tool/`, `build/`, `.idea/`, `*.iml` (Flutter) | Ignored |
| `.venv/`, `__pycache__/`, `.pytest_cache/` (backend); `node_modules/`, `build/`, `.react-router/` (Management) | Ignored |
| Customer `android/app/google-services.json` | **Tracked since the baseline.** Public Firebase client configuration for project `ecohomely-dev` (2.9B F2), not a secret, but tied to decision D4 |
| **Management `.codex/config.toml`** | **Untracked and NOT ignored. Contains an MCP server credential header (`X-Goog-Api-Key`).** Never committed so far, but a bulk `git add -A` would publish it. **Must never be committed** (§6, §7 decision 3) |
| Untracked files > 1 MB | None in any repository |
| Untracked files matching key/cert/keystore/env/database/log/build patterns | None, apart from the `.codex` file above (found by inspection, not by the earlier pattern scans) |

### 1.2 `.gitignore` gaps (proposed, NOT applied)

| Repo | Add | Why |
| --- | --- | --- |
| Backend | `.env.*` + `!.env.example`, `*.log`, `*.db`, `*.sqlite`, `*.sqlite3`, `.coverage`, `htmlcov/`, `*.jks`, `*.keystore`, `*.pem` | Only `.env` is covered today; local databases, logs and coverage output would be committable |
| Management | `.codex/`, `.env.*` + `!.env.example`, `*.log`, `coverage/` | `.codex/config.toml` holds a credential; `.env.local` and similar would be committable |
| Worker / Customer | Optional: `**/GoogleService-Info.plist` until D4 is decided | Keeps a future iOS Firebase file out by default |

These are protection changes, so they wait for approval (§7 decision 4).

## 2. Workflow audit

All four workflows were read in full. The reported tool results are in §8.

| Check | Backend | Worker | Customer | Management |
| --- | --- | --- | --- | --- |
| Least-privilege token | `permissions: contents: read` (workflow level; no job escalates) | same | same | same |
| Actions pinned to verified SHAs | checkout v4.4.0, setup-python v5.6.0 | checkout, flutter-action v2.23.0 | same | checkout, setup-node v4.4.0 |
| Images pinned to verified digests | `postgres:16@sha256:ca0b…` (service); Dockerfile `python:3.12-slim@sha256:a6e3…` | — (no images) | — | Dockerfile `node:24-alpine@sha256:44fc…` (built only via Dockerfile; CI does not build it) |
| Lockfile used | `pip install -r requirements-dev.txt -c constraints.txt` | `flutter pub get --enforce-lockfile` | same | `npm ci` |
| Test / build commands | offline migration render; full pytest (SQLite + PostgreSQL service); `docker build --pull` (not pushed) | `flutter analyze`; `flutter test` | same | typecheck; `npm test` (`vitest run`); build; `prettier --check app tests` |
| Production credentials needed | No. `DATABASE_URL` is a deliberately unreachable placeholder; the PostgreSQL password `e2e` is a throwaway service credential | No | No | No |
| Deploys / provisions cloud | No | No | No | No |
| Secrets referenced | none (`secrets.*` absent) | none | none | none |
| Forked PRs | `pull_request` (not `pull_request_target`): fork runs get a read-only token and no secrets | same | same | same |
| Artifacts uploaded | none (no `upload-artifact`); logs only | none | none | none |
| Branch trigger | `main` | `main` | `main` | `master` |

**Backend contract gate in CI.**
- CI does not set `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS`, so
  `test_client_copies_are_identical` is **skipped** in ordinary CI. This is
  the documented default: CI has no access to the client repositories.
- When the gate *is* requested (`=1`), a missing directory or client
  repository fails (Phase 2.10, tested).
- Therefore: the gate cannot silently skip **when required**; ordinary CI
  does not require it. Enforcing it in CI needs §4.

**PostgreSQL port 55432.**
- On GitHub-hosted runners (a fresh VM per job) there is no collision.
- It collides only on this machine, with the running disposable container,
  if the workflow is emulated locally with `act`. That is a local-emulation
  limitation, not a CI defect.

**Confirmed defects: none.** No workflow was changed.

**Hardening proposals (not applied; §7 decision 5):**

| # | Proposal | Reason |
| --- | --- | --- |
| H1 | `persist-credentials: false` on every `actions/checkout` | No step needs git credentials after checkout. The token would otherwise sit in `.git/config` for the rest of the job. (The Docker build contexts exclude `.git` via `.dockerignore`, so it is not baked into images today.) |
| H2 | A separate `release-gate.yml` (§4) | Runs the contract gate in CI with minimal, short-lived read access |
| H3 | Dependabot (or Renovate) for `github-actions`, `pip`, `pub` and `npm` | Keeps SHA and digest pins and lockfiles current, through reviewed PRs |
| H4 | Single space before the inline comment on `flutter-version` (Worker, Customer) | Cosmetic; Prettier style, as already applied to the other comments |

**Note on what a first CI run will test.** The workflows depend on files
that are still untracked:
- backend: `constraints.txt`, `Dockerfile`, migrations 0014–0023, most tests;
- clients: the contract tests and fixtures;
- Management: the updated lockfile.

**Committing only `.github/` would produce failing or meaningless runs.** CI
is meaningful only after the earlier-phase work is committed (§6).

## 3. Recommended GitHub setup (create only after approval)

| | Backend | Customer App | Worker App | Management App |
| --- | --- | --- | --- | --- |
| Suggested name (private) | `ecohomely-backend` | `ecohomely-customer-app` | `ecohomely-worker-app` | `ecohomely-management-app` |
| Default branch | `main` | `main` | `main` | `master` as today (the workflow triggers on it), **or** rename to `main` and change the workflow's `branches:` in the same commit (§7 decision 2) |
| Workflow files | `.github/workflows/ci.yml` (+ `release-gate.yml` if §4 is approved) | `.github/workflows/ci.yml` | `.github/workflows/ci.yml` | `.github/workflows/ci.yml` |
| Required status checks | `backend-ci / test`, `backend-ci / image` | `customer-app-ci / analyze-and-test` | `worker-app-ci / analyze-and-test` | `management-app-ci / check` |
| Needs other repositories? | **Yes**, read-only, for the contract gate only (§4) | No | No | No |
| Secrets now | **None** | None | None | None |
| Secrets later (separate, approved workflows) | contract-gate App credentials (§4); Azure deploy via **OIDC federation** (no stored cloud secret) in a protected environment; live Azure tests via OIDC | Android upload keystore + passwords and iOS signing, in a protected `release` environment only | same as Customer | Azure deploy via OIDC (protected environment) |

**Branch protection (each default branch):**

> **Superseded (M9c.3.4, Owner decision D12):** the *Required status checks*
> row above and this branch-protection outline are out of date. Backend and
> Customer App: see `docs/m9c3_4_repository_governance.md` (Backend) and
> `docs/repository_governance.md` (Customer App). Worker and Management App
> check names were not re-verified in M9c.3.4.

- require a pull request before merging; at least 1 approval;
- dismiss stale approvals; require review from code owners if a CODEOWNERS
  file is added;
- require the status checks above, and require branches to be up to date;
- block force-pushes and deletion;
- include administrators;
- optionally require linear history and signed commits;
- note: a single-maintainer repository cannot satisfy "1 approval" without a
  second reviewer. Decide (§7 decision 6).

**Actions settings (each repository):**
- **Allowed actions:** GitHub-created actions plus the explicit allow-list
  `subosito/flutter-action@*` (Flutter repos) and, if §4 is adopted,
  `actions/create-github-app-token@*`. Everything else blocked.
- **Require actions to be pinned to a full-length commit SHA,** if the
  setting is available on the plan.
- **Workflow permissions:** "Read repository contents" by default. Do **not**
  allow Actions to create or approve pull requests.
- **Fork pull requests (private repositories):** leave "Run workflows from
  fork pull requests" off. If enabled later: never send write tokens or
  secrets to fork PRs, and require approval for outside collaborators.
- **Artifact and log retention:** e.g. 30 days (nothing is uploaded today).
- **Security:**
  - Dependabot alerts on;
  - secret scanning and push protection where the plan provides them (for
    private repositories this depends on the GitHub plan);
  - this would also guard against files like `.codex/config.toml`.

## 4. Cross-repository contract tests in CI

**What the gate needs:**
- only the three client fixture directories, at the layout the backend
  expects (`tests/contract/export.py` `CLIENT_FIXTURE_DIRS`, relative to
  `ECOHOMELY_CONTRACT_CLIENTS`):
  - `instant/customer/ecohomely_customer/test/contract/fixtures` (31 files);
  - `instant/worker/ecohomely_worker/test/contract/fixtures` (75 files);
  - `dashbord/ecohomely-admin/tests/contract/fixtures` (41 files);
- all three are **untracked today** and must be committed in the client
  repositories first.

`GITHUB_TOKEN` cannot read other private repositories, so some credential is
unavoidable if CI is to run the gate.

| Option | Access granted | Credential | Trade-offs |
| --- | --- | --- | --- |
| **A. GitHub App (recommended)** | App with **Contents: read** only, installed on the three client repositories only | App ID + private key stored as backend Actions secrets in a protected environment; each run mints a **short-lived installation token** scoped to exactly those repositories with `actions/create-github-app-token` (v3.3.0 = `64ab729a6294000f5aa4a4bc0b73d1f32bc45510`, pin by SHA) | Not tied to a person; least privilege; auditable; tokens expire within the hour. Needs an owner to create and install the App |
| B. Read-only deploy keys | One SSH deploy key per client repository, read-only | 3 private keys as backend secrets | Each key is limited to one repository, with no user identity. Three long-lived keys to rotate; slightly more workflow plumbing |
| C. Fine-grained personal token | Contents: read on the three repositories | 1 token as a backend secret | Simple, but tied to a user account and must be renewed on expiry; a person leaving breaks CI. Not recommended |
| D. Keep the manual release gate (status quo) | None | None | No credential at all; relies on running the documented command (runbook §6) before every release. CI never enforces it |
| E. Publish fixtures from the backend (artifact/package) and have each client verify its copy | Clients need read access to the backend artifact | Same problem in the other direction | Shifts, but does not remove, the cross-repository credential; more moving parts |

**Recommended design for option A** (a draft, not applied):
- a separate `release-gate.yml` in the backend;
- triggers: `workflow_dispatch`, pushes to `main` and release tags. **Never
  `pull_request`**: fork PRs get no secrets anyway, and the gate is a release
  check;
- `permissions: contents: read`;
- mint the App token with `repositories:` limited to the three client
  repositories;
- use `actions/checkout` with `persist-credentials: false` and a **sparse
  checkout of only the fixture directory** into
  `clients/instant/customer/ecohomely_customer`,
  `clients/instant/worker/ecohomely_worker` and `clients/dashbord/ecohomely-admin`;
- run the release command with
  `ECOHOMELY_CONTRACT_CLIENTS=$GITHUB_WORKSPACE/clients` and
  `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`, plus the PostgreSQL service as in
  `ci.yml`;
- put the job in a GitHub **environment** (e.g. `release-gate`) whose
  secrets are only available on `main` and tags.

**Until then, option D applies:** the manual gate in
`docs/staging_runbook.md` §6. No credential or secret was created.

## 5. Proposed commit approach

**Principles:**
- explicit paths only;
- never `git add -A`, `git add .` or `git commit -a`;
- dry-run every add with `git add -n`;
- review `git diff --cached` before each commit;
- the owner reviews the earlier-phase work.

Suggested order per repository:
1. `.gitignore` hardening (§1.2).
2. Earlier-phase work, in reviewable groups (by phase or by area).
3. CI files (`.github/`, `constraints.txt`).

## 6. File manifests (nothing staged)

Legend:
- **Safe:** CI/infrastructure files reviewed in Phases 2.9–2.10B, with no
  secrets;
- **Review:** earlier-phase work that is the owner's to approve (application
  code, tests, docs, configuration);
- **Never:** must not be committed.

### 6.1 Backend (47 M, 260 ??)

| Class | Files |
| --- | --- |
| **Safe** | `.github/workflows/ci.yml`; `constraints.txt`; `Dockerfile`; `.dockerignore`; `docs/staging_runbook.md`; `docs/phase2_10b_github_actions_setup_plan.md` |
| **Review: application** | Modified: `alembic/env.py`; `app/main.py`; `app/api/*` (2); `app/auth/*` (2, incl. the 2.9F `dev_actors.py`); `app/core/*` (1); `app/customers/*` (7); `app/db/*` (2, incl. the 2.9F `session.py`); `app/dev/*` (2); `app/jobs/*` (9); `app/workers/*` (2); `requirements.txt`; `README.md`; `.env.example`. Untracked: **migrations `alembic/versions/0014`–`0023`** (10, required by the code); `app/api/production_routes.py`; `app/auth` (2); `app/evidence` (13); `app/incidents` (5); `app/maintenance` (4); `app/packages` (2); `app/quality` (2); `app/reclean` (6); `app/scope_changes` (5); `app/staff` (5); `app/workers` (1); `deploy/` (1: `deploy/azure/provision_evidence_staging.sh`, dry-run by default) |
| **Review: tests** | Modified: 15 `tests/*.py` (incl. `conftest.py`). Untracked: `tests/contract/` (127: scenario, export, the backend fixtures and `test_api_contract_fixtures.py` with the 2.10 gate); 47 test and helper modules (incl. `test_database_hang.py`, `test_http_integration.py`, `http_server.py`, `disposable_db.py`, `production_auth.py`, fakes) |
| **Review: docs** | 23 phase and design documents (`docs/phase1_…` through `docs/phase2_10_…`, `platform_readiness_and_open_decisions.md`, `phase2_production_auth.md`, `bathroom_cleaning_packages.md`) |
| **Never** | `.env`; `.venv/`; `__pycache__/`, `*.pyc`; `.pytest_cache/`; any local database, log or coverage file; any credential |

### 6.2 Customer App (27 M, 100 ??)

| Class | Files |
| --- | --- |
| **Safe** | `.github/workflows/ci.yml` |
| **Review: application** | Modified: `lib/main.dart`; `lib/app/app.dart`; `lib/core/backend/backend_config.dart` (incl. 2.9F profile rule); `lib/core/routing` (2); `lib/core/theme` (2); `lib/features/auth` (2), `bookings` (5), `new_booking` (2); `android/app/build.gradle.kts`; `android/app/src/main/AndroidManifest.xml`; `pubspec.yaml`; `pubspec.lock`. Untracked: `lib/core/theme` (3), `lib/core/widgets` (17), `lib/features/account|bookings|help|home` (7); `assets/` (29) |
| **Review: tests** | Modified: 7 test files. Untracked: `test/contract/api_contract_test.dart` + **`test/contract/fixtures/` (31; required by the contract tests)**; 11 further test files incl. `test/core/backend/release_build_config_test.dart`, `test/live_backend/live_backend_test.dart` (opt-in), `test/support/navigation.dart` |
| **Review: config decision** | `android/app/google-services.json` (already tracked; D4) |
| **Never** | `android/key.properties`, `*.jks`/`*.keystore`; `android/local.properties`; `.dart_tool/`; `build/`; `.idea/`, `*.iml`; `.flutter-plugins-dependencies` |

### 6.3 Worker App (53 M, 1 D, 122 ??)

| Class | Files |
| --- | --- |
| **Safe** | `.github/workflows/ci.yml` |
| **Review: application** | Modified: `lib/main.dart`, `lib/app/app.dart`, `lib/core` (4, incl. `backend_config.dart` 2.9F), `lib/features` (32); `android/app/build.gradle.kts`, `AndroidManifest.xml`; `ios/Runner/Info.plist`, `ios/Runner.xcodeproj/project.pbxproj`; generated plugin registrants under `linux/` (2), `macos/` (1), `windows/` (2); `pubspec.yaml`, `pubspec.lock`; `docs/worker_api_contract.md`. **Deleted + untracked pair:** `android/…/com/example/ecohomely_worker/MainActivity.kt` → `android/…/com/ecohomely/ecohomely_worker/MainActivity.kt` (commit together). Untracked: `lib/core` (1), `lib/features` (20), `lib/shared` (2); `docs/` (2) |
| **Review: tests** | Modified: 3. Untracked: **`test/contract/` (79, incl. 75 fixtures; required)**; `test/core` (5), `test/features` (10, incl. `evidence_upload_ui_test.dart` and `evidence_upload_fakes.dart` with the 2.9D fix); `test/live_backend/` (1, opt-in) |
| **Never** | as Customer; also `build/app/outputs/**` (incl. the orphan `app-release.apk.sha1` and `app-debug.apk`) |

### 6.4 Management App (43 M, 71 ??)

| Class | Files |
| --- | --- |
| **Safe** | `.github/workflows/ci.yml`; `Dockerfile`; `.dockerignore`; `.prettierignore` (excludes the generated contract fixtures) |
| **Review: dependencies** | `package.json`, `package-lock.json` (React Router 7.18.4 from 2.9E, Vite 8.3.4 from 2.10, `@azure/msal-browser` and others from earlier phases) |
| **Review: application** | Modified: `app/api`, `app/config.ts`, `app/jobs` (5), `app/navigation.ts`, `app/offers` (3), `app/overview`, `app/routes` (7), `app/routes.ts`, `app/session`; `vitest.config.ts`; `.env.example`. Untracked: `app/incidents`, `app/jobs` (2), `app/quality`, `app/routes` (7), `app/scopeChanges` (2), `app/session` (2), `app/workers` |
| **Review: tests** | Modified: 16 test files (incl. `helpers.tsx`, `setup.ts`). Untracked: **`tests/contract/` (43, incl. 41 fixtures; required)**; 9 test files (incl. `operations-role-gates`, `entra-quality`, `live-backend` opt-in) |
| **Never** | **`.codex/config.toml` (credential)**; `.env`; `node_modules/`; `build/`; `.react-router/` |

## 7. Owner decisions required before any repository creation, staging, commit or push

1. **Hosting:** GitHub organisation or account; the four **private**
   repository names (§3).
2. **Default branches:** keep `master` for Management or rename to `main`
   (workflow change in the same commit).
3. **`.codex/config.toml`:** confirm it must stay local. Add `.codex/` to the
   ignore rules. Decide whether the key it holds should be rotated (it has
   not left this machine through git).
4. **`.gitignore` hardening** (§1.2): approve.
5. **Workflow hardening H1–H4** (§2): approve any or all.
6. **Branch protection:** required approvals for a single maintainer; who
   reviews.
7. **Commit grouping and authorship** for the large body of uncommitted
   earlier-phase work. It is the owner's work to review; it is not part of
   this task.
8. **Contract gate in CI:** option A (GitHub App), B, C, or keep D (manual).
   Who creates and installs the App.
9. **Customer `google-services.json`** and the Firebase staging project
   (D4).
10. **Security features** (secret scanning, push protection) per GitHub plan.
11. **Dependabot/Renovate** (H3).
12. **`act` local emulation** (Phase 2.10 §1.2), including the
    port-55432 collision.

Owner decisions from earlier phases remain open: the 27 listed in
`docs/phase2_10_ci_validation_and_security_review.md` §7.

## 8. Validation performed (local only; no tool installed)

| Command | Result |
| --- | --- |
| `docker run --rm -v <repo>:/repo:ro -w /repo rhysd/actionlint:1.7.7 -no-color -verbose` (each of the 4 repositories) | exit 0, "Found total 0 errors", in all four. The image bundles **shellcheck 0.10.0**, which actionlint applies to every `run:` script. YAML syntax is parsed by actionlint (no separate parser installed: PyYAML and Node `yaml` absent, not installed) |
| `git ls-remote https://github.com/<action> refs/tags/<tag>` for the 4 pinned actions | All 4 SHAs **VERIFIED** (file = upstream release tag) |
| `docker buildx imagetools inspect docker.io/library/<image>` for the 3 pinned images | All 3 digests resolvable; each index includes `linux/amd64`; each tag still points at the pinned digest |
| `git status --porcelain -uall`, `git ls-files`, `git check-ignore`, `git status --ignored` | §1 inventory |
| Search of untracked/modified files for key, cert, keystore, env, database, log and build patterns, plus the > 1 MB check | No matches; `.codex/config.toml` found by directory inspection (§1.1) |
| `.env.example` review (keys only) | Placeholders and local values only |

Not run (as instructed): GitHub Actions, `act`, remote creation, push.

## 9. Commands to run ONLY after the owner's approval (placeholders in `<>`)

```bash
# 0. Per repository, first: confirm nothing is staged and review the state.
git status --porcelain -uall

# 1. Ignore hardening (after decision 4) — edit .gitignore, then:
git add -- .gitignore
git commit -m "Harden ignore rules"

# 2. Earlier-phase work, in reviewed groups, explicit paths only:
git add -n -- <paths of group N>          # dry run
git add -- <paths of group N>
git diff --cached --stat                   # review
git commit -m "<description of group N>"

# 3. CI files:
git add -- .github/workflows/ci.yml        # backend also: constraints.txt
git commit -m "Add CI workflow"

# 4. Remote and push (after decisions 1-2; by the owner):
gh repo create <owner>/<name> --private --source . --remote origin --push   # or: git remote add origin <url>; git push -u origin <branch>

# 5. Settings (owner, after the first run passes): branch protection with the
#    required checks in §3; Actions allow-list; read-only workflow permissions.
```

Never: `git add -A`, `git add .`, `git commit -a`, `--force` pushes, or
adding `.env`, `.codex/`, keystores, `key.properties` or build output.

## 10. Remaining CI and production blockers

**CI:**
- no repositories or remotes;
- the workflows have never run;
- the first runs depend on committing the earlier-phase work;
- the contract gate is manual until §4 is decided;
- `act` emulation is not installed.

**Production (unchanged from Phase 2.10 §6–7):**
- **Azure:** storage, PostgreSQL Flexible Server (failover, PITR restore
  drill), Container Apps probes and rollback, Key Vault, monitoring. **R10
  residual risks remain, and Azure failover is untested.**
- Firebase and Entra configuration.
- Device testing.
- Production signing with the owner keystore.
- The owner decisions listed there, including `EVIDENCE_STORAGE_REQUIRED`
  approval and the incident rules.

**Not production-ready.**
