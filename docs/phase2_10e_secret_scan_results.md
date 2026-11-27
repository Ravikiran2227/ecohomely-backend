# Phase 2.10E — Gitleaks installation and secret-scan results

> **Nothing was staged, committed, pushed or published.** No repository,
> remote, credential or cloud resource was created. No application code was
> changed. No file was deleted or rewritten, and no `.gitleaksignore` or
> suppression was created.
> - **No secret value appears in this document**, in the console output, or
>   in the scan reports (every report is redacted; checked in §6).
> - This scan **does not prove that all secrets have been eliminated**
>   (§7).
> - `dashbord/dashbord` was not touched.
> - **Not production-ready.**

The only file created in a repository is this document. The Gitleaks binary
and the scan reports live in the session scratch directory, outside every
repository.

## 1. Preconditions

| Precondition | Result |
| --- | --- |
| Management `.codex/config.toml` contains no plain-text credential | **Met (checked locally).** Valid TOML. The `stitch` server has only `url` and `env_http_headers`. `X-Goog-Api-Key` maps to the environment-variable **name** `STITCH_API_KEY` (the documented Codex `env_http_headers` mechanism); `http_headers` is gone. 0 high-entropy literals and 0 Google-key-format strings. 136 bytes, modified 2026-10-17 12:34. Still ignored (`.gitignore:11`) |
| Old provider key revoked or rotated | **Confirmed by the owner** in this session. **Not independently verified:** doing so would require using the key |

## 2. Gitleaks installation

| Step | Result |
| --- | --- |
| Already installed? | No (not on `PATH`, not in winget, no Docker image) |
| Source | Official release `https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/`: `gitleaks_8.30.1_windows_x64.zip` (8,438,883 bytes) and `gitleaks_8.30.1_checksums.txt` |
| Checksum, before extraction | Published SHA-256 `d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e` = computed SHA-256 → **VERIFIED**. Independently cross-checked: the winget manifest for `Gitleaks.Gitleaks` 8.30.1 lists the same SHA-256 for the same URL |
| Extraction | Only `gitleaks.exe` (22,575,104 bytes), into a dedicated scratch `bin` folder; `README.md` and `LICENSE` not extracted. No admin rights; nothing added to `PATH` or installed system-wide |
| Version | `gitleaks version` → **8.30.1** |

## 3. Scan configuration and coverage

**Working-tree configuration** (`gitleaks.toml`, kept in scratch):
- the Gitleaks **default rules** (`[extend] useDefault = true`);
- one path allowlist.

**Exclusions** (directories only; reported in full):

| Excluded directory (any depth) | Why |
| --- | --- |
| `node_modules/` | third-party npm packages |
| `.venv/` | third-party Python packages |
| `build/` | generated build output (Flutter, React Router) |
| `.dart_tool/` | Dart/Flutter tool cache |
| `.react-router/` | generated route types |
| `.gradle/` | Gradle cache |
| `__pycache__/`, `.pytest_cache/` | Python caches |
| `.git/` | git internals (history is scanned separately, §3.2) |

**Not excluded**, because they may hold secrets even though git ignores them:
- `.env` and `.env.*`;
- `.codex/`;
- `android/local.properties`, `key.properties`;
- keystores;
- every tracked, modified and untracked project file.

**Self-test before the real scans:**
- A fake AWS-format key placed under `.codex/` **was found**; the same value
  under `node_modules/` **was excluded**.
- The report and console log contained **0** occurrences of the test value,
  so redaction works.
- The test files were removed afterwards.

### 3.1 Commands (Gitleaks 8.30.1; `<S>` = scratch directory)

**Working trees:**
```
gitleaks dir --config <S>\gitleaks.toml --redact --no-banner --report-format json --report-path <S>\reports\<name>_tree.json <repository>
```

**Full history (all refs):**
```
gitleaks git --log-opts="--all" --redact --no-banner --report-format json --report-path <S>\reports\<name>_history.json <repository>
```

`<repository>`:
- `C:\Users\sathi\OneDrive\Desktop\instant\ecohomely_backend`;
- `…\instant\customer\ecohomely_customer`;
- `…\instant\worker\ecohomely_worker`;
- `C:\Users\sathi\OneDrive\Desktop\dashbord\ecohomely-admin`.

### 3.2 Coverage

| Repository | Working tree scanned | Tree findings | History | History findings |
| --- | --- | --- | --- | --- |
| Backend | ~2.92 MB | 2 | 2 commits, ~1.45 MB | 0 |
| Customer App | ~872.6 KB | 4 | 1 commit, ~515.5 KB | 4 |
| Worker App | ~2.15 MB | 0 | 1 commit, ~1.68 MB | 0 |
| Management App | ~974.3 KB | 0 | 2 commits, ~917.7 KB | 0 |

**Ignored sensitive files, each scanned individually** (bytes scanned = file
size) to prove coverage:

| File | Ignored by git | Bytes scanned | Findings |
| --- | --- | --- | --- |
| Management `.codex/config.toml` | yes | 136 / 136 | **none** |
| Management `.env` | yes | 738 / 738 | none |
| Backend `.env` | yes | 1,133 / 1,133 | none |
| Customer `android/local.properties` | yes | 250 / 250 | none |
| Worker `android/local.properties` | yes | 252 / 252 | none |

## 4. Findings (10; each reviewed individually; none suppressed)

The fingerprint column shows a short SHA-256 of the Gitleaks fingerprint
(file / commit / rule / line). It identifies a finding without revealing the
value.

| # | Repository | File:line | Rule | Where | Fingerprint | Classification | Remediation |
| --- | --- | --- | --- | --- | --- | --- | --- |
| F1 | Backend | `app/evidence/service.py:349` | generic-api-key | working tree (untracked file) | `7ece567457b2` | **False positive / code.** The line is `data = storage.read(upload.incoming_key, max_bytes=limits.max_bytes + 1)`; no string literal | None needed. Optionally an inline `# gitleaks:allow` on this line (owner decision, not applied) |
| F2 | Backend | `app/evidence/service.py:370` | generic-api-key | working tree (untracked file) | `c1e7392749e5` | **False positive / code.** The line is a `storage.read(...)` call that passes the stored object's name variable and a size limit; no string literal. (Quoting the line verbatim makes this document trigger the same generic rule.) | Same as F1 |
| F3 | Customer | `android/app/google-services.json:18` | gcp-api-key | working tree | `9160d42eb09a` | **Public Firebase client configuration.** Android API key for project `ecohomely-dev`, package `com.ecohomely.ecohomely_customer` | **Not suppressed.** Verify the Android-app restriction (package + SHA-1 of the debug, upload and Play signing keys) and the API restrictions (phone-auth APIs only) in Google Cloud; see 2.10D §3. Decision D4 (separate staging/production project) |
| F4 | Customer | `lib/firebase_options.dart:50` | gcp-api-key | working tree | `9efb69052d11` | Public Firebase client configuration (one of 3 distinct keys: web/Android/iOS) | Same as F3. The web key needs an HTTP-referrer restriction, or removal of the web registration if web is not shipped |
| F5 | Customer | `lib/firebase_options.dart:60` | gcp-api-key | working tree | `e0b65ba26159` | Public Firebase client configuration (Android key, the same as F3) | Same as F3 |
| F6 | Customer | `lib/firebase_options.dart:68` | gcp-api-key | working tree | `2fe93e82554c` | Public Firebase client configuration (iOS key) | Same as F3; iOS-app restriction for bundle `com.ecohomely.ecohomelyCustomer` |
| F7 | Customer | `android/app/google-services.json:18` | gcp-api-key | **history**, commit `8269740fcd49` (baseline) | `c74b5abcc4e4` | F3 in history | As F3. Already in history, so removing it from the working tree would not remove it from the repository; restrictions are the control |
| F8 | Customer | `lib/firebase_options.dart:50` | gcp-api-key | history, `8269740fcd49` | `a13999427717` | F4 in history | As F4 |
| F9 | Customer | `lib/firebase_options.dart:60` | gcp-api-key | history, `8269740fcd49` | `d982c2a1445d` | F5 in history | As F5 |
| F10 | Customer | `lib/firebase_options.dart:68` | gcp-api-key | history, `8269740fcd49` | `5e7300340821` | F6 in history | As F6 |

**Summary by class:**

| Class | Count |
| --- | --- |
| Confirmed real credentials | **0 found by this scan.** The former `.codex` key is no longer present (§1) |
| Suspected credentials | **0** |
| Public Firebase client configuration | **8** (4 working tree + the same 4 in the baseline commit; 3 distinct keys) |
| False positives / code | **2** (backend) |
| Test fixtures / placeholders flagged | 0 (the default rules did not flag the test canaries and fake tokens reviewed in 2.10C) |

**No `.gitleaksignore` and no inline allow comments were created.** Firebase
findings stay open until their restrictions and intended usage have been
reviewed by the owner.

## 5. Remediation status

| Item | Status |
| --- | --- |
| Former `.codex` plain-text key | Removed from the file (now an environment-variable reference). Provider-side revocation/rotation **owner-confirmed, not independently verified**. Set `STITCH_API_KEY` at user level for Codex to use the new key |
| Firebase client keys (F3–F10) | **Open:** owner verification of the application and API restrictions, the Auth settings (SMS region policy, App Check, budget alerts) and D4. Then decide whether to record their fingerprints in a reviewed `.gitleaksignore` (the scan output above provides them) |
| Backend false positives (F1–F2) | No credential. Optional inline `gitleaks:allow` (owner decision) so future scans and pre-commit hooks stay quiet |
| Secret scanning after publication | Recommended: GitHub secret scanning and push protection where the plan allows; a Gitleaks pre-commit or CI step (`gitleaks git --staged` / `gitleaks dir`) later, as a reviewed change |

## 6. Validation (after the scans)

| Check | Result |
| --- | --- |
| `.codex/config.toml` ignored | Yes (`.gitignore:11:.codex/`) |
| Sensitive local files staged | None (0 staged files in every repository) |
| Remotes | None in any repository |
| Staged / committed | Nothing staged; HEADs unchanged (`b369f1b`, `8269740`, `bf90711`, `72ee887`) |
| Existing changes preserved | Working trees identical to the Phase 2.10D snapshot except the 2.10D report (Backend 48 M / 262 ??; Customer 27 / 100; Worker 53 M / 1 D / 122 ??; Management 44 / 70). The Worker deletion is preserved |
| Scan reports redacted | All 8 JSON reports: `Secret` = `REDACTED`, 0 unredacted findings; 0 Google-key-format strings in any report or log |

## 7. Remaining risks

- **A scan cannot prove absence.** Gitleaks matches known patterns and
  entropy. Custom or low-entropy secrets, or secrets in binary files, can
  escape it. Combine it with code review and platform push protection.
- **Provider-side rotation** of the former `.codex` key is owner-confirmed
  only. Anything still configured with the old key will fail once it is
  revoked.
- **The Firebase keys are in the Customer history** and will be published
  with the repository. Their protection is the Google Cloud restrictions,
  which have not been verified yet.
- **Gitleaks lives only in the session scratch directory.** Future scans need
  it re-run from the verified binary, or a reviewed permanent installation.
- **Unchanged blockers:**
  - no remotes, and CI has never run;
  - the 2.10B/2.10C/2.10D owner decisions (hosting, names, default branch,
    branch protection, security settings, contract-gate access, commit
    grouping);
  - the production blockers: Azure, including the untested failover and the
    R10 residual risks; Firebase and Entra; devices; production signing;
    `EVIDENCE_STORAGE_REQUIRED` approval; the incident rules.

## 8. Next steps

1. Owner:
   - set `STITCH_API_KEY` at user level;
   - verify the Firebase key restrictions and Auth settings (F3–F10);
   - decide D4 and whether to record accepted fingerprints;
   - decide on inline allow comments for F1–F2.
2. Owner: the 2.10D publication checklist (hosting, names, default
   branches, protection, security settings, contract gate, commit grouping).
3. Then, with approval: re-run both scans immediately before staging. Stage
   by explicit paths per the 40-group manifest, run the §5.7 regression,
   push, and record the real CI results.

**Not production-ready.**
