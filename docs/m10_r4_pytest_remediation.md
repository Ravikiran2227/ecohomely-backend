# M10 / R4 — pytest remediation

Status: **implemented locally, awaiting Owner review** (2026-11-11). Nothing was committed,
pushed, deployed or published. Task source: `docs/m9c3_3_dependency_remediation_task.md` (R4).
Development dependency only: pytest is not in `requirements.txt` and not in the image.

## 1. Advisory

| | |
|---|---|
| Id | GHSA-6w46-j5rx-g56g / CVE-2025-71176 / PYSEC-2026-1845 |
| Published | 2026-01-22 (GitHub advisory) |
| Severity | MEDIUM, CVSS 3.1 6.8 (`AV:L/AC:L/PR:N/UI:N/S:C/C:L/I:L/A:L`) |
| Affected | pytest < 9.0.3. Fixed in **9.0.3** (2026-04-07); no 8.x backport. |
| Issue | On UNIX, pytest uses `/tmp/pytest-of-{user}` as the root of `tmp_path`/`tmpdir`. Another local user can create that path first. |

Upstream fix (PR #14343, commit `95d8423b`, `src/_pytest/tmpdir.py` +24/−2):
- the root's `stat()` and `chmod()` no longer follow symlinks;
- a symlinked root is refused with `OSError` ("… is a symbolic link");
- the existing owner check and the `0o077` permission fix-up now act on the directory itself,
  closing the symlink-swap TOCTOU.

Upstream accepts the remaining DoS: a pre-created directory that someone else owns still makes
pytest stop. The workaround is `TMPDIR` or `--basetemp`.

**Exposure here:**
- Local only, on shared UNIX machines: CI runners and developer laptops.
- Not reachable from the API, and pytest is not installed in the image.
- On the Windows development machine the base is `%TEMP%\pytest-of-<user>` inside the user
  profile.
- GitHub-hosted runners are single-tenant VMs.

The upgrade clears the scan finding and protects any shared Linux runner used later.

## 2. Dependency changes

| | Before | After |
|---|---|---|
| `requirements-dev.txt` | `pytest>=8,<9` | `pytest>=9.0.3,<10` |
| `constraints.txt` | `pytest==8.4.2` | `pytest==9.0.3` |
| pytest's dependencies | pluggy 1.6.0, iniconfig 2.3.1, packaging 26.3, Pygments 2.21.0, colorama 0.4.6 (Windows) | unchanged. 9.0.3 requires `pluggy>=1.5,<2`, `iniconfig>=1.0.1`, `packaging>=22`, `pygments>=2.7.2`, `colorama>=0.4` (win32), Python ≥ 3.10; every existing pin satisfies these. |

- **Venv:** installed with `--require-hashes --no-deps --only-binary=:all:`, using the wheel
  SHA-256 `2c5efc453d45394fdd706ade797c0a81091eccd1d6e4bccfcd476e2b8e0ab5d9`, taken from the
  PyPI JSON API. `pip freeze` differs only in pytest. `pip check` is clean.
  `check_constraints.py` reports 72 pins, CONSISTENT.
- **No pytest plugin** is installed or pinned, so none needed updating.

## 3. Breaking changes in pytest 9 and impact

| pytest 9.0 change | Impact here |
|---|---|
| `PytestRemovedIn9Warning` is now an error (#13779). Covers marks applied to fixtures, `py.path` hook arguments, sync tests requesting async fixtures, and similar. | None. The tests use none of these: no marks on fixtures, no `pytest_*` hooks in `conftest.py`, no async tests. The full run shows **0** pytest deprecation warnings or errors. |
| Overlapping command-line paths collapse (#12083) | None. CI runs `pytest` with no path arguments. |
| CI mode only with a non-empty `$CI`/`$BUILD_NUMBER` (#13766) | Output verbosity only. |
| Python 3.9 dropped (#13719) | None (3.12). |
| `config.args` holds strings only; `config.inicfg` shim (9.0.2) | Not used. |
| Native TOML configuration (`[tool.pytest]`) | Not used. The repository has no pytest ini/toml section. |
| `tmpdir`, `pytest.warns(None)`, yield tests, `py.path` | grep finds no use. 139 uses of `tmp_path`, which is unchanged. |
| JUnit XML (`--junitxml … -o junit_family=xunit2`, read by `scripts/ci/check_pg_coverage.py`) | Checked on a subset under 9.0.3: the file is parsed, and the PostgreSQL-skip detection still fires (83 tests, 8 PostgreSQL skips reported, exit 1, as designed when no database is configured). |

**Compatibility fixes made: none.** No test, `conftest.py` or CI file needed a change.

## 4. Verification

| Check | Result |
|---|---|
| Full suite, pytest 9.0.3, Windows venv, **without PostgreSQL** (`ECOHOMELY_TEST_POSTGRES_URL` and `DATABASE_URL` unset; `-q -p no:cacheprovider`) | **2697 passed, 310 skipped, 28 failed** in 2744 s (45:44). The skips are the PostgreSQL-only tests plus the platform/opt-in skips. |
| Cause of the 28 failures | Unrelated to pytest. All are in areas another stream was changing at the same time: the uncommitted migration `0024_instant_batch_a` (payments, new job statuses and events), which is ahead of the models and of the expected-schema and state-machine tests. Examples: migration/ORM drift (`payment_webhook_events`, …), head `0024_instant_batch_a` ≠ `0023_append_only_audit`, `/ready` 503, `len(JobStatus) == 20` vs 17. None of these files was touched by R4. |
| Control: the failing tests rerun under **both** versions on the same working tree, back to back. pytest 8.4.2 came from a separate `--target` directory placed first on `PYTHONPATH`; the venv was unchanged. | pytest 8.4.2: **6 failed, 22 passed**. pytest 9.0.3: **6 failed, 22 passed**. Same 6 tests, byte-identical assertion messages. (22 of the 28 had passed again by then because the other stream was still editing.) **No pytest-version-dependent failure.** |
| `pip check` / `check_constraints.py` | clean / CONSISTENT |
| pip-audit 2.10.1 over `constraints.txt` (via `security_scan.py --checks python-deps`) | before **1** advisory (pytest 8.4.2 PYSEC-2026-1845; pip-audit lists it twice), after **0**. python-deps check: **PASS** (72 packages). |
| Trivy 0.76.1, DB updated 2026-11-10 19:01 UTC, `ecohomely-api:r4` (`sha256:8d406dd7…`) vs `ecohomely-api:r3` on the same DB | **212 = 212**, identical finding sets, as expected: pytest is not in the image. The R3 document's 197 used the 2026-11-09 DB. The newer DB adds 15 OpenSSL records with no Debian fix yet (see `docs/m10_r5_base_image_investigation.md`). |

The overall scan still **FAILS** on the image findings (R5). This is not a security clearance.

## 5. Limitations

- **The full suite was not run against PostgreSQL** for R4, because another stream owned the
  disposable database at the time. pytest is a test runner, not a database client, and the
  PostgreSQL tests use the same fixtures and APIs as the rest. Still, the PostgreSQL run
  (CI or the next full local run) remains to be done before closing R4, together with
  `check_pg_coverage.py`.
- **The failure baseline is a moving target.** The other stream's uncommitted work
  (migration 0024 and related) changed during the run. Rerun the full suite once that work
  settles, and expect 0 failures.
- **The fix is UNIX-only.** On Windows, pytest's temporary root is in the user's profile, so the
  advisory does not apply there.
- **The accepted DoS remains** (a pre-created `pytest-of-<user>` owned by someone else). Use
  `--basetemp` or `TMPDIR` on shared runners if that ever matters.
