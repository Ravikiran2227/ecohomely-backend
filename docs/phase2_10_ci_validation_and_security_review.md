# Phase 2.10 — CI validation and remaining security review

> **Local only.** Nothing was staged, committed, pushed or deployed. No git
> remote was created.
> - No cloud resource, production infrastructure or shared database was
>   touched; only the disposable PostgreSQL on `127.0.0.1:55432` was used.
> - `EVIDENCE_STORAGE_REQUIRED` and `RE_CLEAN_WORKFLOW_ENABLED` stay disabled.
> - No signing credential was created or exposed.
> - **CI-service execution is BLOCKED** (§1). No GitHub Actions result
>   exists, and none is claimed.
> - **Not production-ready** (§7).

## 0. Repository state

| Repo | Branch @ HEAD | Before (M / ?? / D) | After | Staged | Git remotes |
| --- | --- | --- | --- | --- | --- |
| Backend | main @ `b369f1b` | 47 / 258 / 0 | 47 / 259 / 0 (+ this document) | 0 | **none** |
| Customer App | main @ `8269740` | 27 / 100 / 0 | 27 / 100 / 0 | 0 | **none** |
| Worker App | main @ `bf90711` | 53 / 122 / 1 | 53 / 122 / 1 | 0 | **none** |
| Management App | master @ `72ee887` | 43 / 71 / 0 | 43 / 71 / 0 | 0 | **none** |

- Every file edited in this phase was already untracked or modified, so the
  counts do not move.
- All earlier work was preserved: the React Router 7.18.4 upgrade (all six
  `@react-router/*` / `react-router*` packages still 7.18.4), Node.js 24, the
  backend constraints, the R10 fixes and the profile-build protections.

## 1. CI validation

### 1.1 GitHub Actions: BLOCKED

- None of the four repositories has a git remote or upstream branch.
- The GitHub CLI is not installed.
- All four `.github/` directories are untracked.
- Running the workflows on the intended service needs:
  - the repositories on the CI host with Actions enabled;
  - remotes;
  - an authorized commit and push.

  This phase is not permitted to do any of these.
- **No workflow has run on any CI service.**

**To unblock (owner or an authorized maintainer):**
1. Create the four repositories on GitHub (the workflow syntax is GitHub
   Actions) and enable Actions.
2. Add the remotes; commit and push through the normal review process.
3. Optionally install and sign in to `gh` locally, so runs can be watched and
   their logs read without write access.

Results would then be recorded per repository. Only environment-specific
failures would be fixed, never by skipping tests.

### 1.2 Local emulation with `act`: NOT RUN (installation needs approval)

`act` is not installed. As instructed, the requirements are reported here
first instead of installing it.

| Requirement | Detail |
| --- | --- |
| Binary | nektos/act **v0.2.89** (published 2026-06-01), `act_Windows_x86_64.zip`, 8.0 MB, from the official GitHub release, checked against its `checksums.txt`; or `winget` (available on this machine). No admin rights needed for the zip |
| Runner image | `catthehacker/ubuntu:act-24.04` (amd64; about 0.53 GB compressed). The `full-24.04` image is about 17.7 GB and is not proposed |
| Docker | Present: Docker 29.6.2, linux/x86_64, 16 GB memory |
| Secrets | None needed: the workflows read no secrets |

**Expected limitations even with `act`, each to be documented rather than
worked around:**
- the `image` job's `docker build` needs Docker-in-Docker or a socket mount;
- `subosito/flutter-action` downloads about 1 GB of Flutter SDK per run;
- service-container networking differs from hosted runners. The backend
  `postgres` service binds `127.0.0.1:55432`, which **collides with the
  running disposable PostgreSQL**: it would have to be stopped (it is `--rm`,
  so stopping deletes it) or `act` run with a remapped port. Remapping
  changes the workflow, so it needs a decision;
- `act` is not GitHub: its results are labelled "local emulation" and never
  count as CI results.

**What already exists locally, every phase:** each workflow's commands were
run directly (the suites, analyze, typecheck, build, formatting), plus
actionlint, Docker builds and lockfile checks. This is evidence that the
commands pass, not that the hosted workflows pass.

### 1.3 Third-party actions pinned to commit SHAs

Each SHA was verified at edit time against the official upstream repository
with `git ls-remote`. For every action, both the floating major tag and the
release tag resolve to the same commit, so behaviour is unchanged. The
current major versions are kept.

| Action | Was | Now | Used in |
| --- | --- | --- | --- |
| `actions/checkout` | `@v4` | `@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0` | Backend ×2, Worker, Customer, Management |
| `actions/setup-python` | `@v5` | `@a26af69be951a213d495a4c3e4e4022e16d87065 # v5.6.0` | Backend |
| `actions/setup-node` | `@v4` | `@49933ea5288caeca8642d1e84afbd3f7d6820020 # v4.4.0` | Management |
| `subosito/flutter-action` | `@v2` | `@1a449444c387b1966244ae4d4f8c696479add0b2 # v2.23.0` | Worker, Customer |

- 9 references in 4 files; 0 floating `@vN` references left.
- The diff contains only the `uses:` lines.
- The spacing before inline comments was normalized to one space. Prettier
  requires it; this also fixes the 2.9F `node-version` comment.
- actionlint 1.7.7: **0 errors in all four repositories**.
- Upgrading: re-resolve the tag with `git ls-remote` and replace the SHA and
  its comment together.

### 1.4 Docker images pinned to digests

All three digests are **multi-arch index digests** read from Docker Hub with
`docker buildx imagetools inspect` and cross-checked against a fresh
`docker pull` (`RepoDigests` identical). Each index includes `linux/amd64`,
the platform of GitHub-hosted runners, this machine and Azure Container Apps.

| Image | Pinned digest | Platforms in the index | Where |
| --- | --- | --- | --- |
| `postgres:16` | `sha256:ca0bd484cb98bf4b24eb1010e73fb3fcbd6714d240fbc1a10eea5b7dbecb641d` | 386, amd64, arm/v5, arm/v7, arm64/v8, ppc64le, riscv64, s390x | Backend `ci.yml` service |
| `python:3.12-slim` | `sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1` | same set | Backend `Dockerfile` |
| `node:24-alpine` | `sha256:44fce696f38ba8c987c4db89954051000bbd05ffd8d8659ba15ed4a8602e937f` | amd64, arm64/v8, s390x | Management `Dockerfile`, all 4 stages |

The tag stays in the reference (`tag@sha256:…`) for readability. Each
Dockerfile comment says how to update the digest.

| Validation | Result |
| --- | --- |
| Backend `docker build --pull` | exit 0, `FROM python:3.12-slim@sha256:a6e3…`; Python 3.12.15, x86_64, uid 10001, `import app.main` ok, FastAPI 0.142.2 (constraints honoured). Image removed |
| Pinned `postgres:16` | `postgres --version` → PostgreSQL 16.15 (no server started) |
| Management `docker build --pull` | exit 0, every stage `FROM node:24-alpine@sha256:44fc…` (§3.4) |

### 1.5 Cross-repository contract check: an enforced release gate

`tests/contract/test_api_contract_fixtures.py::test_client_copies_are_identical`:
- **Default (ordinary runs, CI):** unchanged. It is skipped when
  `ECOHOMELY_CONTRACT_CLIENTS` is not set.
- **`ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`:**
  - a missing `ECOHOMELY_CONTRACT_CLIENTS` **fails** with an explicit
    "release gate" message;
  - a client fixture directory missing under it **fails**;
  - with everything present, the copies must be identical (as before).
- **New tests** (no PostgreSQL needed): skip without the gate; fail with the
  gate and no directory; fail with the gate and a directory missing the
  client repositories.

| Configuration (contract module) | Result |
| --- | --- |
| No variables | 10 passed, **1 skipped** (unchanged behaviour) |
| Gate on, clients **not** set | **1 failed** (the copy check, with the release-gate message), 10 passed. This is the intended refusal |
| Gate on + clients set (the release command) | 11 passed |
| Clients set, no gate (previous opt-in) | 11 passed |

**Exact release-gate command** (from the backend repository; the three client
repositories side by side; the disposable PostgreSQL running). It is
documented in the module docstring and in `docs/staging_runbook.md` §6:

```
ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1 \
ECOHOMELY_CONTRACT_CLIENTS=<directory holding the client repositories> \
ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e \
python -m pytest -q -p no:cacheprovider -rs
```

- The full backend suite was run with exactly this command (§5).
- **No CI secret was added and no private repository was accessed.**
- Running the gate inside CI would need read access to the three client
  repositories (a read-only fine-grained token or a GitHub App), which is an
  owner decision.

## 2. Management build-tool security (Option B: Vite 8.3.4)

### 2.1 Advisories closed (all development tooling; the production audit was already 0)

| Package | Before → after | Advisories |
| --- | --- | --- |
| vite | 8.0.7 → **8.3.4** | high GHSA-fx2h-pf6j-xcff (`server.fs.deny` bypass on Windows); moderate GHSA-v6wh-96g9-6wx3 (launch-editor NTLMv2 hash disclosure) |
| postcss | 8.5.9 → 8.5.30 | high GHSA-6g55-p6wh-862q, GHSA-r28c-9q8g-f849; moderate GHSA-qx2v-qp2m-jg93, GHSA-fxqj-rqcc-2cmp |
| nanoid | 3.3.11 → 3.3.20 | high GHSA-28wg-ghj8-5hjv, GHSA-2v37-7h3g-55p8, GHSA-xwg4-73v4-xw9w |
| source-map-js | 1.2.1 → 1.2.2 | high GHSA-68fv-2mgg-jv7q |
| esbuild | 0.27.7 → 0.28.2 | low GHSA-g7r4-m6w7-qqqr (Windows dev-server file read) |

### 2.2 How it was applied

- `npm install --save-dev vite@8.3.4`, then
  `npm update esbuild postcss nanoid source-map-js`. The second command only
  updates within the ranges the packages already declare.
- No `--force`, no `--legacy-peer-deps`, no `npm audit fix`.
- The result is **byte-identical** to the lockfile reviewed in the scratch
  trial. `npm ls --all` exit 0.
- `package.json`: the only change is `"vite": "^8.0.4"` → `"^8.3.4"`.

### 2.3 Lockfile review: 62 entries, all development-only

- **Main packages:**
  - vite 8.0.7 → 8.3.4;
  - rolldown 1.0.0-rc.13 → 1.2.14 (pinned by vite: release candidate →
    stable);
  - `@oxc-project/types` 0.123.0 → 0.154.0;
  - esbuild, postcss, nanoid and source-map-js as above;
  - a nested `vite/node_modules/lightningcss` 1.33.0 (vite 8.3 requires
    ^1.33; `@tailwindcss` keeps its own copy).
- **Platform binaries:**
  - 16 `@rolldown/binding-*` 1.0.0-rc.13 → 1.2.14;
  - 26 `@esbuild/*` 0.27.7 → 0.28.2;
  - 11 `lightningcss-<platform>` 1.33.0 (new, nested under vite).
- **Production tree: 98 entries before, 98 after; none added, removed or
  changed.**
  - React, React DOM, MSAL, the express chain and the six React Router
    7.18.4 packages are untouched.
  - The built runtime image contains no vite, rolldown, esbuild or postcss.
- **Risk:** a toolchain jump (vite 8.0 → 8.3; rolldown RC → 1.2). It is
  mitigated by the identical test, build and smoke results below. Vite 8.0.x
  receives no further patches, so staying current also avoids a forced
  upgrade later.

### 2.4 Validation (real repository)

| Check | Result |
| --- | --- |
| `npm run typecheck` | exit 0 |
| `npx vitest run` | **558 passed, 2 skipped** (26 files + the opt-in live file). The **3 backend-mirror tests passed** (ExclusionReason, JobStatus, OfferStatus); the only skips are the 2 opt-in live-backend tests. Same as 2.9E/2.9F |
| `npm run build` | exit 0. The same 5 informational React Router v8 future-flag notices as 2.9E; no new warnings |
| `npx prettier --check app tests` | clean |
| `npx prettier --check .` | the same **11** pre-existing files as since 2.8E. Briefly 12: the Management `ci.yml` comment spacing from 2.9F and this phase. Fixed (§1.3) |
| `npm audit --omit=dev` | **0 vulnerabilities** |
| `npm audit` (all dependencies) | **0 vulnerabilities** (2.9F: 5, i.e. 4 high, 1 low) |

### 2.5 Node.js 24 container checks (repeated on the final state)

| Check | Result |
| --- | --- |
| In the pinned `node:24-alpine` (Node 24.22.0, npm 11.19.1, x86_64), on a copy of the repo with the backend mounted read-only | `npm ci` exit 0, **0 EBADENGINE**; typecheck 0; vitest **558 passed, 2 skipped**; build 0; prettier clean; audits 0 / 0 |
| `docker build --pull` of the Management image (placeholder public `VITE_ENTRA_*` build arguments) | exit 0; all stages from the pinned digest |
| Runtime | Node 24.22.0; user `node` (uid 1000) for the server process; `NODE_ENV=production`; 90 runtime packages; no build tooling |
| 17-path production-server smoke + `POST /overview` + headers (same script as 2.9E/2.9F) | **Identical** to the 2.9E/2.9F baseline: `/` 302 → `/overview`; the 12 pages 200 with titles; unknown path 404; `.data` 200/202; `__manifest` 204; encoded traversal rendered as a job id; POST without an action **405**; `content-type: text/html; charset=utf-8`, no `x-powered-by` |
| Clean-up | Container and image removed |

## 3. Files changed in this phase

| Repo | File | Change |
| --- | --- | --- |
| Backend | `.github/workflows/ci.yml` | SHA pins (checkout ×2, setup-python); `postgres:16` digest |
| Backend | `Dockerfile` | `python:3.12-slim` digest (CRLF endings preserved) |
| Backend | `tests/contract/test_api_contract_fixtures.py` | Release gate + 3 tests; docstring with the command |
| Backend | `docs/staging_runbook.md` | §6 release-gate step |
| Backend | `docs/phase2_10_ci_validation_and_security_review.md` | This report (new) |
| Worker / Customer | `.github/workflows/ci.yml` | SHA pins (checkout, flutter-action) |
| Management | `.github/workflows/ci.yml` | SHA pins (checkout, setup-node); comment spacing |
| Management | `Dockerfile` | `node:24-alpine` digest in all 4 stages |
| Management | `package.json`, `package-lock.json` | Vite 8.3.4 (§2) |

No application code changed in any repository.

## 4. Security findings summary

| Finding | Status |
| --- | --- |
| 5 Management dev-tooling advisories (4 high, 1 low; 2 extra moderate under vite/postcss) | **Closed.** All-dependency audit 0 |
| Floating action tags (supply-chain) | **Closed.** 4 actions pinned to verified SHAs |
| Floating base and service images | **Closed.** 3 images pinned to verified multi-arch digests |
| The cross-repo contract check could silently skip at release | **Closed for release runs** (gate). Ordinary CI still skips it by design (no access to the client repositories) |
| React Router SSR loads `react-router/dist/development` (pre-existing, 2.9F) | **Open.** Needs a review of React Router's production-build guidance |
| `typescript` present as a peer dependency in the runtime image (pre-existing) | Open, inert. Production audit clean |
| Backend Python dependencies | Pinned by `constraints.txt` (2.9F); no Python vulnerability scanner was run (none installed) |

## 5. Test results (this phase)

| Suite | Command | Result |
| --- | --- | --- |
| Backend, full, **with the release gate enabled** | `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1 ECOHOMELY_CONTRACT_CLIENTS=C:\Users\sathi\OneDrive\Desktop ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e .venv/Scripts/python -m pytest -q -p no:cacheprovider -rs` | **2572 passed, 0 failed, 12 skipped** (21 min). 2569 in 2.9F + 3 gate tests; the copy check **ran and passed** (no skip) |
| Management (real repository) | typecheck / vitest / build / prettier / audits | exit 0 / **558 passed, 2 skipped** / exit 0 / clean (11 pre-existing whole-repo files) / 0 and 0 |
| Management (pinned Node 24 container) | same | same |
| Workflows | actionlint 1.7.7 | 0 errors (all four) |
| Worker / Customer | not rerun | Only their `ci.yml` changed (actions pinned; actionlint clean). No Dart code changed since the 2.9F runs (1041 / 332 passed) |

- **Backend skips (12, expected):** 10 live Azure tests; 2 dialect-specific
  row-lock tests.
- **Failures:** none, apart from the deliberate gate-refusal run in §1.5.
- **Two problems found and fixed during the phase:**
  - the Management whole-repo Prettier regression (§2.4);
  - the first Dockerfile digest edit stopped on its own safety check (CRLF
    line endings) without changing the file, and was redone with the endings
    preserved.

## 6. Release validation plan: checks that need real providers, devices or signing

None of these has been run. Each needs owner approval and, where noted, cost.

### 6.1 CI service

1. Push the four repositories (§1.1). Record each workflow's first result.
2. Fix only environment-specific failures.
3. Turn on branch protection requiring the four checks.
4. Decide whether CI gets read access to the client repositories for the
   contract gate (otherwise it stays the manual gate in runbook §6).

### 6.2 Azure (runbook `docs/staging_runbook.md`; plan `docs/phase2_9b_staging_assessment.md` §9)

1. Evidence storage provisioning (shared key disabled, private containers,
   lifecycle backstop, soft delete). Run the 10 live tests
   (`tests/test_azure_evidence_live.py`) and `ops azure-smoke` with the
   managed identity. Check the diagnostic logs for `AccountKey` access.
2. PostgreSQL Flexible Server: TLS, private access, backups, a **PITR restore
   drill to a new server**, and `alembic upgrade head` as a job.
3. **R10 under Azure.**
   - Validate:
     - planned and unplanned failover;
     - gateway or network interruption;
     - `/health` / `/ready` timing;
     - pooled-request 503 timing (expected ~18 s on a partition);
     - recovery without restart.
   - **Residual risks, still open:**
     - a request already waiting on a pooled connection when the server hangs
       but keeps its TCP alive waits until the server answers;
     - thread pool pressure can delay `/health` under heavy load;
     - `tcp_user_timeout` is Linux-only;
     - Azure failover is entirely untested.
4. Container Apps: liveness on `/health` and readiness/startup on `/ready`;
   revisions, traffic shift and rollback; the maintenance jobs
   (`cleanup-raw`, `integrity-check`) on schedule; Key Vault references;
   alerts.
5. Deploy order and the 15 smoke tests (runbook §6), after the release gate.

### 6.3 Firebase

Separate staging project (D4; needs the Customer config change); phone
sign-in for the Worker and Customer apps on Android; iOS plumbing (URL scheme,
`GoogleService-Info.plist`, APNs; F3/F4) and the iOS Worker registration;
API-key restrictions; test phone numbers; worker linking.

### 6.4 Microsoft Entra

API and SPA registrations, scope and consent; v2 tokens through the
Management App; staff grants (`app.staff.cli`); Quality and Operations role
separation against the real tenant.

### 6.5 Devices (`docs/phase2_5e_device_test_checklist.md`, rows 1–26)

Camera capture, uploads on mobile networks, GPS arrival, permissions, app
restart recovery of the pending-photo queue, and the profile-build refusal at
startup.

### 6.6 Production signing (authorized release process only)

1. Owner upload keystore (never in the repo or chat); `key.properties`.
2. `flutter build appbundle --release` with the remote and Firebase defines.
3. Verify with `apksigner verify --print-certs` (not debug).
4. Play App Signing; register the SHA-1/SHA-256 of the upload and app-signing
   keys in Firebase.
5. iOS: Apple team, provisioning, App Store Connect.

The throwaway-key test (2.9F) proved only the Gradle signing path.

## 7. Outstanding owner decisions (individually)

1. **B1 / D11:** approve `EVIDENCE_STORAGE_REQUIRED=true` (after Azure storage
   verification); until then no production-mode process can start.
2. **I-2:** incident Safety role and alert channel.
3. **I-3:** incident response deadlines.
4. **I-5:** incident resolution and cancellation statuses.
5. **I-7:** incident evidence.
6. **R6:** the incident reporting window (reports are still accepted on any
   assigned job, including completed ones).
7. **The real Operations contact number** (`INCIDENT_OPERATIONS_CONTACT_PHONE`).
8. **Scope-change follow-ups:** customer approval, any job effect, withdrawal,
   notes and evidence.
9. **U5:** issue close without re-clean; follow-up withdrawal (prerequisite
   for re-clean in production).
10. **A / U8:** worker earnings ledger and policy.
11. **Customer pricing** (any charge depends on it).
12. **G:** evidence deletion.
13. **H:** raw soft-delete retention (and the privacy review for D8's 14 days
    of raw photos).
14. **J:** maintenance cadence, alert destination, integrity coverage.
15. **K:** launcher names.
16. **D4:** separate Firebase staging project (and the Customer config change).
17. **D5 / D6:** `DATABASE_URL` in Key Vault; network option (N2 recommended).
18. **D9:** Entra "assignment required" and the staff list and roles.
19. **D12:** iOS in the first staging round.
20. **D13:** staging contact number (empty unless a test number is approved).
21. **D14:** maintenance schedules on in staging.
22. **Audit-table retention:** none approved; any deletion needs its own
    migration.
23. **CI:** create the remote repositories, push, enable Actions (§1.1).
24. **CI contract gate:** whether to grant CI read access to the client
    repositories.
25. **`act` installation** for local emulation (§1.2), including how to
    handle the port-55432 collision.
26. **`android:allowBackup`** for the Worker pending-photo queue.
27. **React Router production build** in SSR: review and decide (§4).

Decided earlier: **I** (profile builds follow the release rules, 2.9F) and
**D10** (Node 24, 2.9F).

**Not production-ready.**
