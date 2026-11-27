# M10 / R3 — pyasn1 remediation

Status: **implemented locally, awaiting Owner review** (2026-11-10). Nothing was
committed, pushed, deployed or published. Task source:
`docs/m9c3_3_dependency_remediation_task.md` (R3). Owner decision: Option B
(upgrade plus targeted regression tests).

## 1. Advisories

All four were published 2026-10-30 and are fixed in **pyasn1 0.6.5** (upstream PR #132).

| | |
|---|---|
| Severity | HIGH, CVSS 3.1 7.5 (`AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H`) |
| Impact | CPU exhaustion inside `decode()` of attacker-supplied ASN.1 input; no confidentiality or integrity impact |

| Advisory | Affected | Vulnerable code |
|---|---|---|
| CVE-2026-119194 / GHSA-fm9c-5rcf-2q5p | 0.3.3 – <0.6.5 | Decoding a BER/CER/DER container **without a schema**: every component's TagSet went into a growing set. Tag ids crafted so their hashes collide make this quadratic. |
| CVE-2026-119195 / GHSA-9m75-vc3g-4x39 | <0.6.5 | Constructed OCTET STRING and character strings; indefinite-length `ANY`. Each fragment re-copied the value accumulated so far. |
| CVE-2026-119196 / GHSA-2qm8-x737-gmw5 | <0.6.5 | Constructed BIT STRING with many fragments: shift-and-copy per fragment. |
| CVE-2026-119197 / GHSA-mm57-4v3p-rchx | <0.6.5 | Binary REAL with a large mantissa: built byte by byte with big-integer shifts. |

The fix changes only `pyasn1/__init__.py` (version) and `pyasn1/codec/ber/decoder.py`
(+61/−41; the DER and CER decoders inherit it):
- the tag classification set is bounded to two entries;
- fragments are collected and joined once;
- the REAL mantissa uses `int.from_bytes`.

There is no API change.

## 2. Dependency changes

| | Before | After |
|---|---|---|
| `constraints.txt` | `pyasn1==0.6.4` | `pyasn1==0.6.5` |
| `requirements.txt` | (not declared) | `pyasn1>=0.6.5,<0.7` |
| pyasn1-modules | 0.4.2 | 0.4.2 (unchanged; requires `pyasn1>=0.6.1,<0.7`) |

- **Venv:** installed from a hash-checked requirement (wheel SHA-256
  `4017b0fce125096b8573b39c989fdb1a4b19cf761e683398184550fea0e66587`, identical to PyPI).
  `pip freeze` differs only in pyasn1. `pip check` is clean. `check_constraints.py` reports CONSISTENT.
- **Image (`ecohomely-api:r3`):** pip differs from r2 only in pyasn1, and dpkg is identical.
  No Dockerfile change.

## 3. Reachability

pyasn1 is only a transitive dependency: google-auth → pyasn1-modules → pyasn1. No ECOHOMELY code imports it.

- **The only importer:** across the whole environment, only `google/auth/crypt/_python_rsa.py` imports pyasn1.
- **That importer isn't used:** google-auth uses `_python_rsa` only for key objects from the
  pure-Python `rsa` package. That package is **not installed**: `_python_rsa` fails to import with
  "No module named 'rsa'".
- **The path Firebase actually uses:** google-auth's `RSAVerifier.from_string`, which the Firebase
  certificate check calls, always uses `_cryptography_rsa`.
- **Runtime evidence:** the test guard verifies a Firebase ID token against an **X.509
  certificate**, the format Google serves and the one `_python_rsa` would have parsed with pyasn1.
  It then imports every module under `app/`. No `pyasn1`, `pyasn1_modules`, `rsa` or
  `_python_rsa` module is loaded at any point. This holds in the venv and in the image.

**Conclusion:** none of the four advisories was reachable before R3. The upgrade is defence in
depth and clears the scan findings. The guard tests fail if a future dependency change makes
the code reachable.

## 4. Tests — `tests/test_pyasn1_hardening.py` (32)

All inputs are synthetic, built in the test, and bounded (at most about 8.3 MB). No network access.

| Area | Tests |
|---|---|
| Patched version | installed pyasn1 equals the constraints pin and is ≥ 0.6.5; `requirements.txt` floor present; pyasn1-modules 0.4.2 and accepts the new version |
| CVE-2026-119194 | a schemaless SEQUENCE with 300 distinct long-form tags decodes every component in order. **No timing test** (see §6). |
| CVE-2026-119195 | constructed OCTET STRING (BER, and DER with a schema), constructed UTF8String and indefinite-length `ANY` decode correctly; 8000 × 1 KiB fragments of each decode within 2 s |
| CVE-2026-119196 | aligned and unaligned constructed BIT STRING decode correctly; DER refuses it without a schema; 32,000 fragments decode within 2 s |
| CVE-2026-119197 | binary REAL values decode exactly; a 200,000-byte mantissa decodes within 2 s |
| DER correctness | round trip of a SEQUENCE (INTEGER, UTF8String, OCTET STRING, BIT STRING, REAL, OID) |
| Nested strings | a nested constructed OCTET STRING yields its logical value. 0.6.4 returned the inner headers (`b"ab\x04\x02cd\x04\x02efgh"`). |
| Malformed / overflow | 9 inputs (truncated, length beyond the input, length field too long, trailing bits > 7, empty fragment declaring trailing bits, REAL exponent out of range, missing end-of-contents) raise `PyAsn1Error`. 0.6.4 raised a bare `ValueError` for the empty fragment. |
| Reachability guard | `rsa` absent; subprocess-based Firebase verification and app import load no ASN.1 module; google-auth uses `_cryptography_rsa`; `_python_rsa` cannot be imported |

**Performance budgets:** each performance test allows 2 s, with one retry to absorb a noisy
machine. Measured timings:

| Input | 0.6.4 | 0.6.5 |
|---|---|---|
| Strings, 8000 × 1 KiB | 3.8–4.2 s (Linux image) | ≤ 0.12 s |
| BIT STRING, 32,000 fragments | 5.1–11.3 s | ≤ 0.27 s |
| REAL, 200,000-byte mantissa | 8.3–10.7 s | about 0.001 s |

**Results:**

| Environment | Result |
|---|---|
| Windows venv, 0.6.5 | **32 passed** |
| Linux image r3 (with the TLS tests) | **75 passed** |
| Linux image r2, pyasn1 0.6.4 (negative control) | **8 failed**, 67 passed: version, 5 performance, nested string, empty-fragment overflow |
| Windows, with the 0.6.4 wheel placed first on the import path | same 8 failures (smaller string sizes at the time; final sizes confirmed on Linux) |

The negative control shows the tests detect the vulnerable version on both platforms.

## 5. Verification

| Check | Result |
|---|---|
| Full suite (Windows venv, disposable PostgreSQL 16), run 2 | **2935 passed, 14 skipped, 0 failed** (1:00:14). R2 baseline 2903 passed + 32 new tests. |
| Full suite, run 1 (not counted) | 2933 passed, 14 skipped, **2 setup errors**. Both were `psycopg ConnectionTimeout` to the disposable database, at 75% and 83% of the run, in `test_re_clean_workflow.py` and `test_scope_changes.py`. Rerunning both files on a fresh database: 110 passed, 1 skipped. Run 2 is clean. |
| CI checks: constraints, offline migrations, config profiles, migration drift, PostgreSQL coverage | all exit 0; NO DRIFT at `0023_append_only_audit`; pg coverage RESULT: OK (2949 tests) |
| Firebase, Google auth, Entra, Azure, auth, production authorization, CORS, config, evidence access denials, TLS, pyasn1 tests | 366 passed, 31 skipped (10 opt-in live Azure, 20 PostgreSQL-only run in the full suite, 1 Windows-only OS-store skip), 0 failed |
| `docker build` | OK, `ecohomely-api:r3` (`sha256:e8174207…`), USER 10001 |
| `scripts/ci/docker_smoke.sh` | RESULT: OK; uid 10001 everywhere. Existing warning: image Python 3.12.15 vs CI 3.12.4. |
| pip-audit 2.10.1 | **1** (was 5): pytest 8.4.2 PYSEC-2026-1845 (R4, development only) |
| Trivy 0.76.1 (same DB snapshot as R2, updated 2026-11-09 12:54 UTC) | **197** (was 201), **CRITICAL 0**. Removed: exactly the four pyasn1 CVEs. Nothing added. Remaining: Debian 193 (R5), pip 6 (R5). |

The overall scan still **FAILS** by design until R4 and R5 are done. This is not a security clearance.

## 6. Limitations

- **Tag collisions (CVE-2026-119194) are not reproduced.**
  - The quadratic case needs tag ids crafted so their TagSet hashes collide.
  - Simple distinct ids decode linearly on 0.6.4 and 0.6.5 alike (3,200 vs 6,400 ids: ×2.0 on both).
  - No collision generator was built.
  - The control is the version floor plus a behavioural test of the fix's promise (every
    component kept, in order). The fix itself is verified only by reading the upstream diff.
- **Timing tests depend on the machine.**
  - Budgets give 0.6.5 at least 7× headroom.
  - On the fastest machine measured (the Linux image), the 0.6.4 string cases exceed the budget
    by about 2×. A much faster machine could let 0.6.4 pass those three; the version test
    would still fail.
  - On a heavily overloaded CI runner, 0.6.5 could in principle exceed 2 s. The retry reduces this.
- **The reachability guard checks today's dependency set.**
  - If `rsa` is installed later (for example by `google-auth[rsa]`), the guard fails. That is
    the intended signal to review.
- **The scan reflects the 2026-11-09 Trivy snapshot.**
  - Advisories published after it are not included. A refreshed DB may show different counts.
- **The fix is new.**
  - 0.6.5 is two weeks old, and OSV lists no advisories against it.
