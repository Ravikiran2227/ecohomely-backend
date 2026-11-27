# ECOHOMELY Instant MVP – Cycle 2: consolidated completion report

Date: 2026-11-11. Status: **implemented locally; all required verification passed (§7); ready for the Owner to close Cycle 2.**

Rules followed throughout:
- Nothing committed, pushed or deployed. No production activation and no staging or production migration.
- Migrations and tests ran only on the disposable local PostgreSQL (`127.0.0.1:55432`) and temporary SQLite.
- No live Razorpay transactions or credentials (mock provider only). No payouts.
- No cancellation fee, and no invented prices or GST.
- No reset, restore, stash or other destructive git operation. Existing uncommitted work is preserved.
- Regular Services untouched. Bathroom Cleaning is still disabled.

Contract as built: `docs/instant_cycle2_batch_a_contract.md`. Bathroom investigation: `docs/bathroom_cleaning_support_investigation.md`. R5: `docs/m10_r5_base_image_investigation.md`.

## 1. Owner decisions (2026-11-11) and how each was implemented

| # | Decision | Implementation | Evidence |
|---|---|---|---|
| 1–2 | Cancellation fee zero; full refund | Already true. `FEE_ACTIVE = False`, a code constant, not configuration; the policy docstring now records the Owner decision. Every cancellation refunds paid − already refunded. | `test_a_late_customer_cancellation_is_free_and_refunded_in_full` |
| 3 | No automatic no-show charge or refund | Already true; recorded in the docs. | `test_no_show_never_refunds_or_charges_automatically` |
| 4 | Configurable unpaid-booking expiry, 15 min | `INSTANT_PAYMENT_EXPIRY_MINUTES` (default 15, range 1–1440), frozen per order as `payments.expires_at`. Checkout carries `expires_at` and is withdrawn after it. New `python -m app.payments.ops expire-unpaid` (lease-locked, batched, JSON report, exit codes like the evidence jobs) cancels expired bookings as the system (`payment_expired`, fee 0), **after asking the provider whether the order was paid**, so a customer who paid in time keeps the booking. A capture after cancellation is refunded in full. | 11 expiry tests + 2 contract fixtures |
| 5 | Confirmed Razorpay capture before dispatch | A valid checkout signature now triggers a server-to-server check (`GET /v1/payments/{id}`). Only `captured` moves the booking. `authorized`/`created` gives `capture_pending` and waits for the signed webhook; `failed` gives `failed`. A dispatch gate in `compare_and_set` refuses every move to validated, ready_for_dispatch, offered, assigned or accepted without `payments.captured_at` (409 `payment_not_captured`). | 8 tests incl. all 5 gated targets; capture-pending fixture |
| 6 | Bathroom Cleaning stays disabled | No flag or code change. | §4 |
| 7 | GST and prices not finalized | No price or GST change; prices stay PROVISIONAL and production still refuses pricing. | — |
| 8 | Keep completed jobs in today's count | Worker app: today's and upcoming counts include completed, quality-passed and re-clean jobs again. Only `cancelled`/`no_show` are left out, because they never became work. | Worker tests |
| 9 | Keep current price formatting | No change (paise shown only when non-zero). | — |
| 10 | Four missing Admin endpoints | `GET /operations/workers` (list, `active`/`q`/paging; no phone or UID); `GET /operations/workers/{id}` (aggregate of availability, capacity, skills, qualifications, training, territories); `GET /operations/territories?include_inactive=true`; `GET /operations/catalog` (services, courses, vocabularies, all read from backend modules; no Bathroom Cleaning). Admin app: a new Workforce Readiness page, a "Current setup" card on the worker page, inactive territories listed, and catalog-driven lists. | 30 backend tests, 4 contract fixtures, Admin contract tests |

Migration 0024 was **amended in place** for decisions 4–5: `payments.expires_at` NOT NULL, attempt source `reconciliation`, outcome `capture_pending`. It has never been applied outside disposable databases. PG drift check: NO DRIFT at `0024_instant_batch_a`.

Two engineering fixes made along the way:
- `confirm_payment` now locks the job, then the payment. This is the same order cancellation uses, so concurrent confirm and cancel can't deadlock on PostgreSQL.
- The Razorpay transport no longer sends a JSON body on GET.

## 2. Additional approved work

- **Worker API contract documentation:** `worker/docs/worker_api_contract.md` has a new Cycle 2 section covering the new statuses (and which a worker sees), offer `cancelled`, `payment_status` (never an amount, omitted when absent), 409 on cancelled jobs, and the Operations-only no-show. It is sourced only from the backend contract and fixtures.
- **Admin refunds against a running local backend:** done.
  - Setup: the backend (uvicorn, dev auth, Cycle 2 flags, mock provider) on a fresh disposable database `ecohomely_live_c2` on the throwaway PG server, migrated to 0024 and seeded.
  - A priced booking was created and paid through the real customer routes. *Bathroom Cleaning was enabled only on this throwaway test server, because the only priced packages are Bathroom ones, the same as the contract scenario.*
  - The Admin app's own API client and payment functions were run through the Admin dev server proxy (`:5174`; your `:5173` server was untouched). New opt-in file `tests/live-backend-payments.test.ts`, skipped unless its env vars are set: **4/4 passed**.
    - read and list the payment;
    - `"100.50"` → 10050 paise through the form's parser;
    - refund `processed`;
    - same-key replay returns the same refund;
    - same key with a different body → 409;
    - over-refund → 409;
    - re-read shows `partially_refunded`, 10050 refunded and 107832 refundable;
    - Quality → 403, anonymous → 401;
    - a domain 404 is told apart from an unmounted route: against a second backend with payments off, `routeDisabled` = true.
  - The existing live read harness also passed: 2/2.
  - Afterwards the servers were stopped and the live database dropped.
  - **Limits:** the browser extension wasn't connected, so this exercised the app's real API and parsing layer over real HTTP, not clicks in the UI. The UI itself is covered by the vitest component tests.
- **Bathroom Cleaning investigation (not enabled):** `docs/bathroom_cleaning_support_investigation.md`.
  - **Root cause:** every Ops, worker, training, territory and dispatch path keys on the four-service `SERVICES` list.
  - **Main risk:** adding Bathroom Cleaning to that list would expose it to customers even with the flag off, so the first change must be a separate list of services Operations can run.
  - **Already generic:** dispatch, capacity, evidence and quality review need almost no change.
  - **Owner inputs needed:** final prices and GST classification, durations and bathrooms per booking, an approved checklist, qualification and training rules (separate skill or Cleaning?), evidence and safety rules, customer copy, payout per package, and whether the existing "Bathroom Deep Clean" temporary option stays.
- **R5:** options for selection in §5.

## 3. Test evidence (actual runs, 2026-11-11, after all changes)

| Check | Result |
|---|---|
| Backend: Owner-decision tests `test_instant_cycle2_owner_decisions.py` | 25 passed (SQLite); with migration 0024: 46 passed on PG |
| Backend: Batch A + providers | 98 passed |
| Backend: financial-boundary guard (updated for Cycle 2, R9 checked on the builder) | 3 passed |
| Backend: Admin endpoints `test_operations_workforce_reads.py` | 30 passed; related workforce/territory/auth files 712 passed (SQLite) |
| Backend: contract fixtures, cross-repo (`ECOHOMELY_CONTRACT_CLIENTS`) | 8 passed, 3 skipped (PG-only parametrisations on SQLite); **162 fixtures** (customer 53, worker 83, admin 60) |
| Backend: PG drift / offline migration SQL / constraints pins / config profiles | NO DRIFT at 0024 / OK / CONSISTENT / exit 0 |
| Worker: `flutter analyze` + `flutter test` | no issues; **1205 passed, 3 skipped, 0 failed** |
| Customer: `flutter analyze` + `flutter test` | no issues; **935 passed, 6 skipped, 0 failed** |
| Admin: typecheck + vitest | clean; **708 passed, 6 skipped, 0 failed**. One earlier full run had 1 failure in `offer-expiry.test.tsx` while the machine was busy; it passed alone (28/28) and in the clean full rerun. |
| Admin live refunds (running backend) | 4/4 + 2/2 (§2) |
| **Full backend suite on PostgreSQL** (one controlled serial run) | **see §3.1** |

### 3.1 Full PostgreSQL suite (first attempt; superseded by §7)

**NOT completed.** I ran the one Owner-authorized controlled run:
- serial pytest, no parallel workers;
- the same command as CI (`pytest -q -p no:cacheprovider -rs --junitxml … -o junit_family=xunit2`) against the disposable PG;
- no other jobs of mine running.

It started 2026-11-11 06:26:43Z. At about 41% (≈1,322 tests, ~29 min) Claude Code stopped it because the **machine ran critically low on memory**. That was not a test failure: free memory fell from ~8.5 GB to ~2.6 GB, and other applications on the machine were running.

- **Results up to the stop: 1,309 passed, 11 skipped, 2 failed.**
  - Both failures were `tests/test_financial_boundaries.py`. That Phase 2.8A guard asserted that *no* money tables or columns exist; it predates the Owner-approved Cycle 2 payments.
  - **Fixed:** the guard now allows exactly the approved Cycle 2 payment tables, job price and fee columns, and payment routes, and still fails on any worker earnings, payout, commission or ledger data.
  - R9 ("re-cleans are never charged") is now checked on the follow-up builder itself: it copies no price field, starts `requested`, and never touches payments. The file passes, 3/3.
- **No JUnit XML was written**, so `scripts/ci/check_pg_coverage.py` could not run.
- As the Owner instructed, I did **not** restart the run.
- An earlier attempt (before the Owner decisions) also stopped for memory at ~25% (828 passed, 10 skipped, 1 failed). Its single failure, an account-deletion pin, was fixed.
- Coverage of the ~59% not reached in this run: every test file touched by Cycle 2 was run on its own and passes (§3 table). In addition, the earlier SQLite-only full run gave 2697 passed, 310 skipped, 28 failed. All 28 were Batch A pins, since fixed and re-run.

**To complete it**, run it once from a normal terminal with other applications closed. Or start Claude Code with `CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP=1` and ask me to rerun:

```
cd instant/ecohomely_backend
set ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e
.venv\Scripts\python -m pytest -q -p no:cacheprovider -rs --junitxml=pytest-junit.xml -o junit_family=xunit2
.venv\Scripts\python scripts/ci/check_pg_coverage.py pytest-junit.xml --min-tests 2700
```

## 4. Remaining blockers and known limits

1. **Go-live prerequisites for payments:**
   - Razorpay keys, the SDK in the customer app, a webhook secret, and an end-to-end test in Razorpay **test mode**.
   - The account on automatic capture. With manual capture, bookings stay `capture_pending`; no capture call is implemented.
   - **The `expire-unpaid` job must be scheduled** (e.g. every minute). Until it runs, an unpaid booking stays pending.
2. **Prices are PROVISIONAL placeholders**, and GST is not finalized (Owner decision 7). Production refuses pricing, and therefore payments.
3. **Bathroom Cleaning is disabled** (Owner decision 6), so priced bookings (all Bathroom packages) can't be validated by Ops yet (`service_unknown`). Owner inputs are in §2.
4. **Release blockers carried over from Cycle 1** are unchanged: no remotes or CI runs, debug signing, dev Firebase, public `/docs`.
5. **Admin follow-ups (small):**
   - The Coverage page and Dispatch still use mirrored service and workforce lists. They are pinned to the backend by tests, and can move to `/operations/catalog`.
   - The worker list has no `workforce_type` filter.
6. **Customer `pubspec.lock`** shows a large diff against HEAD. It was already modified before this cycle; the only Cycle 2 change is `crypto` moving from dev to main dependencies at the same version. Review it before any commit.
7. The stray `grep.exe` from my own transcript search has since exited on its own; nothing of mine is left running.

## 5. R5 — base image options (Owner selected R5-1 without exceptions; results in §7.3)

Results are from the scan of 2026-11-11 (Trivy DB 2026-11-10). Today's image has 212 findings: 206 Debian, 6 pip.

| Option | What changes | Findings after | Fixable left | Trade-offs |
|---|---|---|---|---|
| **R5-1 (recommended)** | Re-pin `python:3.12-slim@sha256:5e2bdb1b…` (Python 3.12.16, apt 3.0.4); exact `zlib1g` security upgrade; remove pip from the final image; replace the R2 step with an emSign-G3-absence check; grouped 90-day exceptions for the rest | **201** | **0** | Several Dockerfile changes plus a reviewed exceptions file. Needs a re-pin cadence (monthly, and on each DSA). |
| R5-2 minimal | Re-pin the digest only | 208 | 1 Debian (zlib1g, HIGH) + 6 pip | Smallest change; zlib1g and pip findings stay. |
| R5-3 | R5-2 + remove pip | 202 | 1 (zlib1g) | No per-package pins; zlib1g waits for a newer base. |
| R5-4 | Distroless python3-debian13 | 282 | 0 | **More** findings, Python 3.13, no shell. A separate migration decision. |
| R5-0 | Defer | 212 | 5 Debian (3 HIGH) + 6 pip | No change; the scan keeps failing on the fixable HIGH findings. |

Every option needs the rebuilt image verified: full suite, `docker_smoke.sh`, TLS trust-store tests and the security scan. Images were built locally only and nothing was pushed.

## 6. Can Cycle 2 be closed?

**Superseded by §7.4:** the full PostgreSQL suite and the coverage gate now pass, so every closure condition is met. The text below is the earlier status.

**Not yet** (at the time). All implementation and the per-app verification are done, and every application suite passes:
- Worker 1205 passed
- Customer 935 passed
- Admin 708 passed, including live refunds against a running backend
- Backend contract and cross-repo checks pass

The Owner's required **full PostgreSQL backend suite and the PG coverage check are still incomplete** (§3.1): the machine ran out of memory, not a test failure. Per the instruction, Cycle 2 is **not** declared closed. Once that one run passes and `check_pg_coverage.py` reports OK, Cycle 2 can be closed with no further code changes expected.

## 7. Final verification (Owner authorization "Cycle 2 final verification", 2026-11-11)

### 7.1 Full PostgreSQL suite — one controlled run, segmented

To keep any single process from accumulating memory, the one run was split into 8 consecutive pytest processes in collection order.
- Serial, with no xdist and no other job of mine running.
- Same flags as CI, each batch writing its own JUnit XML.
- Disposable PG `127.0.0.1:55432`.
- Started 07:18:38Z; 3,158 tests collected in 110 files.

| Batch | Files (first … last) | Passed | Skipped | Failed |
|---|---|---|---|---|
| 1–6 | `tests/…` in collection order up to batch 6 | 2,364 | 12 | 0 |
| 7 (464 tests, `test_readiness.py` … `test_skills_qualifications.py`) | the first attempt was stopped by the reaper after ≈26 tests (no XML); **completed** as 5 foreground chunks (7a–7e) | 464 | 0 | 0 |
| 8 (318 tests, `test_territory_coverage.py` … `test_workforce_coverage.py`) | **completed** as 3 foreground chunks (8a–8c) | 317 | 1 | 0 |
| **Total** | **3,158 of 3,158 collected** | **3,145** | **13** | **0** |

- Per batch: 456/10, 351/0, 369/1, 401/0, 415/0, 372/1 (passed/skipped), all exit 0.
- The 13 skips:
  - 10 opt-in live Azure tests.
  - 2 "PostgreSQL only" parametrisations on SQLite.
  - 1 OS-PEM trust-store check that does not apply on Windows; it is covered in the image by §7.3.
- **No test was skipped for lack of a PostgreSQL database.**
- Batches 7–8 were completed after the user's go-ahead ("continue" on option (a)).
  - They ran as 8 foreground pytest chunks, each capped at 580 s, with the same flags and database. The longest took 4 min 25 s.
  - Batches 1–6 were not rerun.
- **Merged report:** 3,158 test cases, matching the collected ids one for one, with no duplicates.
- **One failure on the first try of chunk 8a, fixed:**
  - `test_tls_trust_store.py::test_the_image_installs_the_fixed_debian_trust_store` still pinned the R2 step text (`--only-upgrade ca-certificates=…`), which R5 deliberately replaced with a build-time guard.
  - The test now pins the R5 guard: the exact ca-certificates version check, plus the G3 certificate being absent from both `/usr/share/ca-certificates` and `/etc/ssl/certs`. The override-variable checks are unchanged.
  - Chunk 8a was rerun in full and passed: 101 passed, 1 skipped.
- **Dockerfile-reading tests:** batches 1–6 ran before the R5 Dockerfile edit. The only other test that reads the Dockerfile, `test_m9a_production_hardening.py` in batch 5, was rerun against the R5 Dockerfile: 17/17 passed.
- No pytest process was left behind. Nothing was killed.
- Disclosure: the runner's per-batch memory figure (`peak_rss_mb` = 4) is **invalid**. On Windows it measured the venv launcher stub, not the Python test process. No memory figure for the tests is claimed.
- Machine memory during the run swung between 1.4 and 8.5 GB free, driven by other applications (browser, ChatGPT, WSL, a Supabase stack, a Node project), none of which were touched.

### 7.2 Other required checks

| Check | Result |
|---|---|
| PG coverage gate `check_pg_coverage.py --min-tests 2700` on the complete merged report | `tests: 3158 passed: 3145 skipped: 13 failed/errored: 0` — **RESULT: OK** (an earlier check on batches 1–6 alone failed on count, 2376 < 2700) |
| Corrected legacy money guard `test_financial_boundaries.py` | **3/3 passed** inside the full run (batch 4) |
| Migration 0024 on a fresh disposable DB | upgrade head → `0024`, 4 payment tables, `expires_at` NOT NULL; downgrade → `0023`, 0 payment tables, 0 Cycle 2 job columns; re-upgrade → `0024`, 4 tables, 3 job columns. Refusal paths: `test_migration_0024_batch_a.py` passed in the full run. DB dropped afterwards. |
| Schema drift / offline SQL / constraints / config profiles | **NO DRIFT** at `0024_instant_batch_a` / OK / CONSISTENT / exit 0 |
| Backend contract fixtures + HTTP integration on PG | 34 passed |
| Worker | analyze clean; **1205 passed, 3 skipped** |
| Customer | analyze clean; **935 passed, 6 skipped**; `pubspec.lock` not modified (diff still 401 insertions, pre-existing) |
| Admin | typecheck exit 0; **708 passed, 6 skipped** (41 files: 39 passed, 2 skipped) |

### 7.3 R5 applied: re-pin, zlib1g, pip removed, no exceptions

The Dockerfile changes are listed below. The Dockerfile is untracked; the pre-R5 copy is kept outside the repo.
- `FROM python:3.12-slim@sha256:5e2bdb1b…` (Debian 13.7, Python 3.12.16).
- The R2 ca-certificates upgrade is replaced by build-time checks. The build fails unless ca-certificates is `20250419+deb13u1` and the emSign ECC Root CA – G3 is absent.
- `zlib1g` is upgraded to exactly `1:1.3.dfsg+really1.3.1-1+deb13u1` from trixie-security. This is not a general upgrade. The build fails on any other version.
- `pip` is uninstalled after the requirements are installed. The build fails if the pip module or the `pip`, `pip3` or `pip3.12` scripts remain.
  - The first build failed on a `command -v pip` check, because the RUN shell had cached pip's path. The check now tests the files directly.
  - Removing pip is safe: the API never runs pip, pip is not a requirement, and migrations run through `alembic`.

| Verification of `ecohomely-api:r5` (`sha256:7fe306c8650d…`, 111 MB) | Result |
|---|---|
| Build | exit 0, all build-time guards passed |
| In-image | G3 absent from Python's default SSL context and from the OS store; 148 roots in the bundle; DigiCert Global Root G2/CA, ISRG Root X1, Microsoft RSA Root 2017, Baltimore present; pip module and scripts absent; `app.main` imports; uid 10001; zlib1g and ca-certificates at the expected versions |
| `scripts/ci/docker_smoke.sh` (`SKIP_BUILD=1 IMAGE=ecohomely-api:r5`) | **RESULT: OK**, 0 failures, 1 warning (Python 3.12.16 vs the CI note's 3.12.4, by design); `/health` 200, `/ready` 503 → `alembic upgrade head` → 200, HEALTHCHECK healthy, non-root, no secrets in the image |
| Trivy 0.76.1 (DB 2026-11-10 19:01 UTC) via `security_scan.py --checks image` | **201 findings, 0 with a fix available**; HIGH 47, MEDIUM 74, LOW 65, UNKNOWN 15; all Debian; 0 pip; 0 secrets; RESULT FAIL because no exception is filed (Owner: none yet) |

Compared with r4 (212), the scan clears all 11 fixable findings: zlib1g, the base-image fixes and 6 pip. Nothing new was added.

The exact remaining list is in `docs/m10_r5_remaining_vulnerabilities.md`, for Owner review. It gives package, installed version, advisory, severity, fixed version (none) and Debian status: 199 affected, 2 fix_deferred.

The 47 HIGH records come from **11 distinct advisories**:

| Upstream | Advisories | Records |
|---|---|---|
| util-linux | CVE-2026-76642, -78408, -78409, -78410 | 36 (across 9 binaries) |
| SQLite | CVE-2026-119373, -119374, -119379 | 3 |
| ncurses | CVE-2025-69720 | 4 |
| systemd | CVE-2026-16742 | 2 |
| acl | CVE-2026-54369 | 1 |
| perl-base | CVE-2026-9538 | 1 |

### 7.4 Verdict

**Every verification the Owner required has passed:**
- Full PostgreSQL backend suite: 3,145 passed, 13 skipped, 0 failed of 3,158.
- PG coverage gate: OK.
- Corrected money guard: 3/3.
- Migration 0024: upgrade, downgrade and re-upgrade all work.
- No schema drift.
- All four application suites.
- R5 applied and verified.

Under the Owner's stop rule, Cycle 2 can now be closed. **The closure itself is the Owner's decision.**

Open items carried forward (they are not part of the closure criteria):
- The 201 unfixed Debian findings await the Owner's exception decision (`docs/m10_r5_remaining_vulnerabilities.md`).
- The go-live prerequisites in §4.

Nothing was committed, pushed or deployed.
