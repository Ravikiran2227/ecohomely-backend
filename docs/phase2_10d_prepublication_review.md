# Phase 2.10D — Final pre-publication security review

> **Read-only review.** Nothing was staged, committed, pushed, reset, cleaned
> or stashed. No repository, remote or credential was created. No tool was
> installed.
> - No secret value appears in this document or in any command output kept
>   for it.
> - The suspected key was **not** tested, used, rotated or revoked.
> - **This review does not claim that the key has been rotated or that
>   secrets have been eliminated.** A dedicated scanner has not yet run.
> - `dashbord/dashbord` was not touched.
> - **Not production-ready.**

The only file created in this phase is this document.

## 1. Management key status (`.codex/config.toml`)

| Check (value never printed) | Result |
| --- | --- |
| File present | Yes: 171 bytes, **last modified 2026-10-11 08:57**, before Phase 2.10C, so unchanged since the finding |
| `X-Goog-Api-Key` field | Present, 53 characters, **still a real-looking literal** (not a placeholder, not an environment-variable reference) |
| Ignored | Yes (`.gitignore:11 .codex/`); 0 entries in `git status` |
| In git history | No (0 commits touch `.codex`) |

**Owner action still required:**
- The local file still holds the same plain-text value.
- Whether the key has been rotated on the provider side cannot be determined
  locally without using it, which is not allowed.
- Owner actions:
  1. rotate the key with its provider (Google Cloud / the Stitch MCP
     service);
  2. replace the local value, preferably with a reference to a user-level
     secret or environment variable outside the repository;
  3. restrict the new key to the APIs it needs.

## 2. Secret-scanner preparation (Gitleaks)

**Installed?**
- No: not on `PATH`, not among the winget links, no local Docker image.
- Not installed in this phase.

**Official options (latest release v8.30.1, published 2026-03-21):**

| Option | Source | Size | Permissions |
| --- | --- | --- | --- |
| Portable zip | GitHub release `gitleaks/gitleaks` → `gitleaks_8.30.1_windows_x64.zip`, with `gitleaks_8.30.1_checksums.txt` to verify the SHA-256 | 8.0 MB | No admin; extract to a user folder (e.g. `%LOCALAPPDATA%\Programs\gitleaks`) |
| winget | `winget install --id Gitleaks.Gitleaks --version 8.30.1` (publisher Gitleaks LLC; installer type "portable (zip)", the same release URL) | 8 MB | No admin (per-user portable install) |
| Docker image | `zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f` (multi-arch index; includes linux/amd64; `:latest` currently has the same digest) | image pull | Docker access (present); repositories mounted read-only |

### 2.1 Scan configuration (to create in the session scratch directory, never in a repository)

`gitleaks.toml`. This uses the default rules and skips only dependency and
build directories, so ignored local secret files (`.env`, `.codex/`) **are**
still scanned:

```toml
title = "ECOHOMELY pre-publication scan"
[extend]
useDefault = true
[allowlist]
description = "third-party dependencies and build output, not project content"
paths = ['''(^|[\\/])(node_modules|\.venv|build|\.dart_tool|\.react-router|\.gradle|__pycache__|\.pytest_cache)([\\/]|$)''']
```

### 2.2 Exact commands (run only after approval)

`<S>` is the scratch directory. The repositories are the four paths above.

**History (every commit on every ref):**
```
gitleaks git --log-opts="--all" --redact --no-banner --report-format json --report-path <S>\gitleaks_backend_history.json    C:\Users\sathi\OneDrive\Desktop\instant\ecohomely_backend
gitleaks git --log-opts="--all" --redact --no-banner --report-format json --report-path <S>\gitleaks_customer_history.json   C:\Users\sathi\OneDrive\Desktop\instant\customer\ecohomely_customer
gitleaks git --log-opts="--all" --redact --no-banner --report-format json --report-path <S>\gitleaks_worker_history.json     C:\Users\sathi\OneDrive\Desktop\instant\worker\ecohomely_worker
gitleaks git --log-opts="--all" --redact --no-banner --report-format json --report-path <S>\gitleaks_management_history.json C:\Users\sathi\OneDrive\Desktop\dashbord\ecohomely-admin
```

**Working trees (tracked, modified, untracked and ignored local files, minus
the dependency and build folders):**
```
gitleaks dir --config <S>\gitleaks.toml --redact --no-banner --report-format json --report-path <S>\gitleaks_backend_tree.json    C:\Users\sathi\OneDrive\Desktop\instant\ecohomely_backend
gitleaks dir --config <S>\gitleaks.toml --redact --no-banner --report-format json --report-path <S>\gitleaks_customer_tree.json   C:\Users\sathi\OneDrive\Desktop\instant\customer\ecohomely_customer
gitleaks dir --config <S>\gitleaks.toml --redact --no-banner --report-format json --report-path <S>\gitleaks_worker_tree.json     C:\Users\sathi\OneDrive\Desktop\instant\worker\ecohomely_worker
gitleaks dir --config <S>\gitleaks.toml --redact --no-banner --report-format json --report-path <S>\gitleaks_management_tree.json C:\Users\sathi\OneDrive\Desktop\dashbord\ecohomely-admin
```

**Docker equivalent** (one example; the others are analogous):
```
docker run --rm -v "C:\Users\sathi\OneDrive\Desktop\instant\ecohomely_backend:/repo:ro" -v "<S>:/out" \
  zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f \
  dir --config /out/gitleaks.toml --redact --no-banner --report-format json --report-path /out/gitleaks_backend_tree.json /repo
```

Caveat: `gitleaks git` inside the container may refuse a mounted repository
owned by another user ("dubious ownership"). If so, the history scan uses the
portable binary instead. The check is not bypassed.

**Redaction guarantees:**
- `--redact` replaces the secret in both console output and the JSON report
  (`Secret` and `Match` become `REDACTED`).
- Reports stay in the scratch directory and are never committed.
- What gets copied into project documents is only `RuleID`, `File`,
  `StartLine`, the short `Commit` and `Fingerprint`, produced by a small
  summarising step that never reads the `Secret` or `Match` fields.
- Exit code: 0 means no findings; 1 means findings, to be reviewed rather
  than suppressed.

**Expected findings, to classify rather than ignore:**
- S1 (`.codex/config.toml`, ignored local file; owner rotation);
- S2/S3 (Customer Firebase client keys, public by design).

Any **accepted** Firebase-key fingerprints could later be listed in a
committed `.gitleaksignore` in the Customer repository (owner decision).
Nothing else may be allow-listed without review.

## 3. Customer Firebase configuration

Read structurally; key values not printed.

| Item | Value |
| --- | --- |
| Firebase project | `ecohomely-dev` (also used by release builds today: decision D4) |
| Android app id / package | `com.ecohomely.ecohomely_customer`, the same in `google-services.json`, Gradle `applicationId` and `namespace` |
| iOS bundle id | `com.ecohomely.ecohomelyCustomer` (Xcode `PRODUCT_BUNDLE_IDENTIFIER`); tests `…RunnerTests` |
| Platforms in `firebase_options.dart` | web, android, ios (linux/macos/windows branches present) |
| API keys | **3 distinct keys** (web, Android, iOS). The Android key in `firebase_options.dart` is the same key as in `google-services.json` |
| Other | `measurementId` present (Analytics) in the web options; no OAuth clients in `google-services.json`; **no `GoogleService-Info.plist`**; 0 iOS URL schemes (F3); no App Check package; `firebase_core` ^4.15.0, `firebase_auth` ^6.7.0 |

**To verify in the Google Cloud console** (APIs & Services → Credentials, for
project `ecohomely-dev`). No setting was changed.

| Key | Application restriction to verify | API restrictions to verify |
| --- | --- | --- |
| Android | "Android apps": package `com.ecohomely.ecohomely_customer` with the SHA-1 of every signing key in use: the debug key (development), the owner's upload key, and the Play App Signing key | Only what the app calls. For phone auth: Identity Toolkit API, Token Service API, Firebase Installations API. Add Firebase App Check API only if App Check is adopted. Nothing unrelated (e.g. Maps) |
| iOS | "iOS apps": bundle id `com.ecohomely.ecohomelyCustomer` | Same list as Android |
| Web | "HTTP referrers": only the hosts actually used (e.g. `ecohomely-dev.firebaseapp.com`, plus any hosting domain; `localhost` only for development) | Same list, plus what the web build actually uses. **If the Customer App is not shipped for web, consider removing the web app registration**, or restrict it tightly |

**Also verify in Firebase (Authentication):**
- **Phone sign-in:**
  - SHA-256 fingerprints registered for Play Integrity / SafetyNet;
  - **SMS region policy limited to the intended country (e.g. India only)**,
    to limit SMS-pumping fraud and cost;
  - authorized domains;
  - test phone numbers for staging only.
- **App Check** for Auth: recommended before launch (not yet integrated).
- **Budget and usage alerts** on the project (SMS has per-message cost).
- **iOS:** the URL scheme (reversed client id), `GoogleService-Info.plist`
  and APNs before any iOS phone sign-in (2.9B F3/F4).
- **A separate staging and production Firebase project** instead of
  `ecohomely-dev` in release builds (D4).

The Worker App has no Firebase values in the repository (`--dart-define`
only). Its keys get the same restriction review once its Firebase
registration exists.

## 4. Commit manifest revalidation

| Check | Result |
| --- | --- |
| `git status --porcelain -uall` vs the Phase 2.10C snapshots | **Only addition:** Backend `?? docs/phase2_10c_git_secret_protection.md`. Nothing removed. Customer, Worker and Management identical |
| Files modified after the 2.10C report was written | **None** in any repository |
| Classifier re-run (same rules as 2.10C) | 309 + 127 + 176 + 114 = **726 files, each assigned exactly once, 0 unclassified**. The only group change: **B14 Documentation 15 → 16** (the 2.10C report). This document will make it 17 |
| Sensitive local files | Backend `.env`; Customer and Worker `android/local.properties`; Management `.env` and `.codex/config.toml`: all present, **all ignored, none in the commit candidates**. No candidate path matches `.env`, `.codex/`, `key.properties`, `local.properties`, `*.jks`, `*.keystore`, `*.pem` or `*.p12` |
| Staged / remotes | 0 / none, in all four |
| Worker deletion | Preserved (`D android/…/com/example/ecohomely_worker/MainActivity.kt`) |

The 40-group manifest of `phase2_10c_git_secret_protection.md` §6 remains
valid, with B14 extended by the 2.10C and 2.10D reports.

## 5. Publication checklist (each item an owner decision or action; none started)

### 5.1 Before anything is staged

- [ ] **Rotate the `.codex` key** and replace the local value (§1).
- [ ] **Approve a Gitleaks install** (zip, winget or the pinned Docker
      image). Run the §2.2 history and working-tree scans. Review every
      finding with redacted output only.
- [ ] Decide how accepted Firebase-key findings are recorded (a
      `.gitleaksignore` with fingerprints, or no allow-listing).
- [ ] **Verify the Firebase key restrictions** and Auth settings (§3).
      Decide D4.

### 5.2 Hosting and repositories

- [ ] Hosting account or organisation.
- [ ] Four **private** repositories. Suggested names: `ecohomely-backend`,
      `ecohomely-customer-app`, `ecohomely-worker-app`,
      `ecohomely-management-app`.
- [ ] Default branches: `main` for Backend, Customer and Worker. Management:
      keep `master` (its workflow triggers on it), or rename to `main` and
      change `branches:` in the same commit.

### 5.3 Branch protection (each default branch)

- [ ] Pull request required; approvals (decide how a single maintainer
      reviews); stale approvals dismissed.
- [ ] Required checks:
  - `backend-ci / test` and `backend-ci / image`;
  - `customer-app-ci / analyze-and-test`;
  - `worker-app-ci / analyze-and-test`;
  - `management-app-ci / check`.
  - **Superseded (M9c.3.4, D12):** these check names are out of date. Backend
    and Customer App: see `docs/m9c3_4_repository_governance.md` (Backend)
    and `docs/repository_governance.md` (Customer App). Worker and Management
    App names were not re-verified in M9c.3.4.
- [ ] Branches up to date before merge; no force-push; no deletion;
      administrators included.

### 5.4 GitHub security settings (each repository)

- [ ] Actions: allow GitHub-created actions plus `subosito/flutter-action`
      (Flutter repositories), and `actions/create-github-app-token` only if
      the contract gate uses an App. Require full-SHA pinning if available.
- [ ] Default workflow token "read"; Actions may not create or approve PRs.
      Fork PR workflows off (private).
- [ ] Dependabot alerts on; Dependabot/Renovate version updates (decision).
- [ ] Secret scanning and **push protection** where the plan provides them.
      Expect alerts for the Customer Firebase client keys (classify as
      public client keys after the restrictions are verified).
- [ ] Artifact and log retention (e.g. 30 days).

### 5.5 Contract-gate access

- [ ] Choose: **GitHub App with Contents: read on the three client
      repositories only** (recommended), read-only deploy keys, a
      fine-grained token (not recommended), or keep the **manual gate**
      (`docs/staging_runbook.md` §6).
- [ ] If an App: who creates and installs it; a backend `release-gate`
      workflow (never on `pull_request`) in a protected environment
      (2.10B §4).

### 5.6 Initial commits

- [ ] Use the 40-group manifest (2.10C §6) in the stated order, or approve
      fewer, larger groups.
- [ ] Explicit paths only (`git add -n -- <paths>` first, then `git add --`).
      Never `-A`, `.` or `-a`. Review `git diff --cached` per commit.
- [ ] Worker group W3: the deletion and the replacement `MainActivity.kt`
      together.
- [ ] CI files last; push only after every group is committed.
- [ ] Before the push: a final `git status --porcelain -uall` must show no
      sensitive file, and the Gitleaks scan must be reviewed.

### 5.7 Full regression after the commit sequence (before the push)

The commits must not change any file content, so the following must
reproduce the Phase 2.10 results on the final commit:

- [ ] Backend: the release-gate command (staging runbook §6), expected
      **2572 passed, 12 skipped**, with the contract copy check running and
      passing.
- [ ] Worker: `flutter analyze` (no issues) and `flutter test`, expected
      **1041 passed, 3 skipped**.
- [ ] Customer: `flutter analyze` and `flutter test`, expected
      **332 passed, 1 skipped**.
- [ ] Management: `npm run typecheck`, `npx vitest run` (expected **558
      passed, 2 skipped**), `npm run build`, `npx prettier --check app
      tests`, `npm audit --omit=dev` and `npm audit` (0 / 0).
- [ ] actionlint on all four workflows. A `git status` that is clean except
      for the intended local-only (ignored) files.
- [ ] After the push: record each CI workflow's **actual** result. Do not
      treat any run as passed until it has completed.

## 6. Outstanding owner actions

1. Rotate the `.codex` key and replace the local value.
2. Approve the Gitleaks installation method; then the scans run (redacted).
3. Verify the Firebase key restrictions and Auth settings; decide D4.
4. Choose hosting, names and default branches.
5. Branch protection, security settings, Dependabot.
6. Contract-gate access model.
7. Approve the commit grouping.

Plus the open items from 2.10B §7 and 2.10 §7, including:
- the production blockers: Azure, with the untested failover and the R10
  residual risks;
- Firebase and Entra configuration;
- devices;
- production signing;
- `EVIDENCE_STORAGE_REQUIRED` approval;
- the incident rules.

## 7. Safe next steps

1. Owner: items 1–3 of §6.
2. With approval: install Gitleaks by the chosen method and run §2.2. Report
   only redacted summaries; fix or classify each finding.
3. Owner decisions 4–7, then staging per §5.6, the regression in §5.7, and
   the push. Then record the real CI results.

**Not production-ready.**
