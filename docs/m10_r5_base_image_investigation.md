# M10 / R5 — base image investigation (Debian packages and bundled pip)

Status: **investigation, awaiting Owner decision** (2026-11-11). Nothing in the repository was
changed for R5: no Dockerfile, base-image digest, requirements or exception entry. Nothing was
committed, pushed, deployed or published. The images named below are local only. Task source:
`docs/m9c3_3_dependency_remediation_task.md` (R5).

## 1. Method

| | |
|---|---|
| Scanner | `scripts/security/security_scan.py --checks image`, Trivy 0.76.1 (the pinned version, same binary as R1–R3) |
| Trivy DB | **updated 2026-11-10 19:01 UTC** (downloaded 2026-11-11). This is newer than the 2026-11-09 snapshot used in M9c.3.3 and R1–R3, so the totals are not directly comparable with those documents (§2). |
| Counting | the script's distinct (package, advisory) records, aliases merged. "Fix" means Trivy reports a fixed version for this Debian release. |
| Registry | `docker pull` only. No push, no deployment. |

Images scanned (all on the same DB):

| Name | Reference | What it is |
|---|---|---|
| current base | `python:3.12-slim@sha256:a6e34c59…` (created 2026-10-06) | the digest pinned in the Dockerfile |
| refreshed base | `python:3.12-slim@sha256:5e2bdb1b…` (created 2026-11-05) | `python:3.12-slim` and `python:3.12-slim-trixie` today (same index digest) |
| `ecohomely-api:r4` | built from the unchanged Dockerfile | today's application image |
| `ecohomely-api:r5-candidate` | the Dockerfile with **only** the `FROM` digest replaced, built from a copy outside the repository | what a re-pin would produce |
| `ecohomely-api:r5-experiment` | r5-candidate plus, in a throwaway container: `apt-get install --only-upgrade zlib1g` and `pip uninstall pip` | evidence for options B and C below; not a proposed build method |
| distroless | `gcr.io/distroless/python3-debian13:latest` | base only, for comparison |

## 2. Results

| Image | Total | Debian | pip | Debian with a fix | HIGH (fix / no fix) |
|---|---|---|---|---|---|
| current base `a6e34c…` | 213 | 207 | 6 | 6 | 3 / 47 |
| `ecohomely-api:r4` (= r3) | **212** | 206 | 6 | 5 | 3 / 47 |
| refreshed base `5e2bdb…` | 208 | 202 | 6 | 1 | 1 / 47 |
| `r5-candidate` (re-pin only) | **208** | 202 | 6 | 1 | 1 / 47 |
| `r5-experiment` (re-pin + zlib1g + no pip) | **201** | 201 | 0 | **0** | 0 / 47 |
| distroless python3-debian13 | 282 | 282 | 0 | 0 | 0 / 89 |

- **Change since the R3 document (197):** the newer DB adds 15 records (5 OpenSSL CVEs ×
  `libssl3t64`, `openssl`, `openssl-provider-legacy`), all "affected", no Debian fix yet.
  Nothing was removed. r3 and r4 give identical finding sets (pytest is not in the image).
- **Script summary line for r4:** "HIGH 4/47, MEDIUM 6/74, LOW 1/65, UNKNOWN 2/15" (fix / no fix).
  - It counts raw Trivy records (214 records, 212 distinct after merging aliases), so its HIGH
    count with a fix is 4, where the table above has 3.
  - The six MEDIUM/LOW findings with a fix are the pip findings.

### Findings with a fix available (r4)

| Package | Installed | Advisory | Fixed in | In refreshed base? |
|---|---|---|---|---|
| apt, libapt-pkg7.0 | 3.0.3 | CVE-2026-109518 / DSA-6607-1 (HIGH, RCE via hard-link reuse on download retries) | 3.0.4 | **yes**, 3.0.4 |
| liblzma5 | 5.8.1-1+deb13u1 | DSA-6549-1, TEMP-1147318-639065 (GHSA-5qpq-xqfv-j9pg) | 5.8.1-1+deb13u2 | **yes** |
| zlib1g | 1:1.3.dfsg+really1.3.1-1+b1 | CVE-2026-76844 / DSA-6613-1 (+ CVE-2026-85091, CVE-2026-27171) (HIGH) | 1:1.3.dfsg+really1.3.1-1+deb13u1 | **no** (still `+b1`; the fix is in `trixie-security`, `apt list --upgradable` shows it) |
| ca-certificates | (base: 20250419) | DSA-6572-1 | 20250419+deb13u1 | **yes** (already fixed in our image by the R2 `RUN` line) |
| pip | 25.0.1 | 6 advisories (§4) | 26.2.0 for all six | **no** (still 25.0.1) |

### Refreshed base: other checks

| Check | Current `a6e34c…` | Refreshed `5e2bdb…` |
|---|---|---|
| Debian | 13.7 | 13.7 |
| Python | **3.12.15** | **3.12.16** (CI pins 3.12.4, M9c.3.2 finding still applies) |
| ca-certificates | 20250419 | **20250419+deb13u1** |
| emSign ECC Root CA – G3 | present | **absent** (C3, C1, G1 remain, as in Debian's fixed package) |
| pip | 25.0.1 | 25.0.1 |
| setuptools / wheel | not installed | not installed |

- **The R2 `RUN` line becomes redundant** on the refreshed base: the candidate build logged
  "ca-certificates is already the newest version (20250419+deb13u1)", and its `test` checks
  passed. Keep the trust-store tests (`tests/test_tls_trust_store.py`). If the line is removed,
  keep a build-time `test` that the G3 file is absent, so a future rollback of the digest fails
  the build.
- **The candidate builds and imports the application** (`python -c "import app.main"` in the
  experiment container). The full suite, `docker_smoke.sh` and the trust-store tests were
  **not** run on the candidate: that is part of implementing whichever option is chosen.

### The remaining 201 unfixed Debian findings

- Debian status: 199 "affected", 2 "fix_deferred"; 42 packages.
- **HIGH: 11 distinct CVEs, 47 package records.**
  - util-linux family: 4 CVEs × 9 binary packages (`bsdutils`, `libblkid1`, `libmount1`, `mount`, …);
  - `libsqlite3-0`: 3;
  - `libacl1`, `ncurses` (3 packages), `libsystemd0`/`libudev1`, `perl-base`: 1 each.
- Most records are in `libc6`/`libc-bin` (22 each) and `libsqlite3-0` (14).
- None has a Debian fix today. A digest re-pin can't remove them. Only Debian updates, a
  smaller base, or exceptions can.

### Distroless is not a drop-in improvement

- `gcr.io/distroless/python3-debian13` ships **Debian's Python 3.13.5**, not 3.12. Moving to it
  is a Python minor-version migration, and wheels for every dependency would need rebuilding or
  re-verifying.
- Trivy reports **more** findings there (282; HIGH 89, all unfixed). The Debian `python3.13`
  and `libpython3.13-*` packages are tracked by Debian CVE data: 21 records each. The official
  `python:` images build Python from source, so their CPython has no OS package for Trivy to
  match.
- It also includes Kerberos libraries (23 records each).
- No shell, so `docker_smoke.sh`, the `HEALTHCHECK` (uses `python -c`, fine) and any `RUN` step
  need rework (multi-stage build).
- Conclusion: distroless lowers the attack surface (no shell, no apt, no pip), but it does not
  reduce the scan count. Treat it as a separate project, not as the R5 fix.

## 3. Python patch level

- Image Python goes 3.12.15 → 3.12.16 with the re-pin.
- Trivy does not report CPython CVEs for the official images (no OS package to match), so a
  stale patch level is invisible to the scan. Re-pinning regularly is the only control.
- The CI interpreter (3.12.4) still differs from the image. Unchanged by R5. Aligning them is
  the open M9c.3.2 item.

## 4. The "pip 6" findings

- **What they are:** the six `python-pkg` findings are all **pip 25.0.1**, the copy the official
  image installs into `/usr/local/lib/python3.12/site-packages` (`ensurepip`/get-pip).
- **Not from us:** pip is not in `requirements.txt` or `constraints.txt`, and
  `check_constraints.py` treats it as installer tooling. setuptools and wheel are not in the
  image.

| Advisory | Severity | Fixed in |
|---|---|---|
| CVE-2025-8869 / GHSA-4xh5-x5gv-qwph (symlink checks on sdist extraction) | MEDIUM | 25.3 |
| CVE-2026-1703 / GHSA-6vgw-5pg2-w6jp (path traversal, crafted wheel) | LOW | 26.0 |
| CVE-2026-3219 / GHSA-58qw-9mgm-455v (archive handling) | MEDIUM | 26.1 |
| CVE-2026-6357 / GHSA-jp4c-xjxw-mgf9 (malicious package) | MEDIUM | 26.1 |
| CVE-2026-8643 / GHSA-wf93-45jw-7689 (entry-point name path traversal) | MEDIUM | 26.1.2 |
| CVE-2026-13346 / GHSA-qwm4-qh6w-59xr (malicious index) | MEDIUM | 26.2.0 |

- **Exposure:** pip runs only at **build time**, in one `RUN pip install -r requirements.txt -c
  constraints.txt` from PyPI.
  - That build is not hash-checked (`--require-hashes` is not used), which is a separate,
    pre-existing supply-chain gap.
  - At runtime the API never invokes pip. The container runs as uid 10001, which cannot write
    to site-packages.
  - All six advisories need pip to install attacker-controlled artifacts. **Not reachable at
    runtime.**
  - Build-time exposure is limited to PyPI serving a malicious version of a pinned package.
- **Remediation, either of:**
  1. remove pip from the final image (`python -m pip uninstall -y pip` as the last root step,
     or a multi-stage build that copies only site-packages). The experiment confirms this
     clears all six and the app still imports. Side effect: no `pip` for debugging inside
     the running container.
  2. upgrade it first (`pip install pip==26.3` hash-pinned, before installing requirements).
     This fixes the build-time exposure too. It needs a pin to maintain, and new pip advisories
     will reappear in the image.
  Doing both (upgrade for the build, uninstall at the end) gives the smallest exposure.

## 5. Options for the Owner

| Option | Change | Result (this DB) | Trade-offs |
|---|---|---|---|
| **A. Re-pin the digest** to `sha256:5e2bdb1b…` | the `FROM` line only. Optionally drop the R2 `RUN` line, keeping an absence `test`. | 212 → **208**. Clears apt (HIGH) and liblzma5. Python 3.12.16. | Smallest change. zlib1g (HIGH) and pip 6 remain. Needs the full suite, smoke test and TLS tests on the new image. The digest goes stale again, so it needs a re-pin cadence (e.g. monthly, plus on every DSA). |
| **B. Targeted apt upgrades** (like R2) | `apt-get install --only-upgrade zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1` (and apt/liblzma5 if A is not taken), with version `test`s | with A: 208 → 207 (zlib1g cleared) | Exact and auditable, but each pin is manual and expires as Debian moves on. The build depends on `deb.debian.org` serving that exact version (it is dropped from the mirror when superseded). |
| **C. Remove (or upgrade) pip** in the final image | one `RUN`, or a multi-stage build | −6 (all pip findings) | Removes a build-only tool from the runtime image. Loses in-container pip. Multi-stage is cleaner, but a larger Dockerfile change. |
| **D. Time-limited exceptions** for the unfixed Debian findings | 201 entries in `security/vulnerability-exceptions.toml` (≤ 90 days each, per the scan policy) | scan can pass | Needed in any case for the 201 "affected" findings while the base is Debian. Large list, must be renewed. Should be grouped and justified per package (e.g. util-linux/login/mount not invoked by the API; sqlite not used by the app, which uses PostgreSQL). New DB entries will keep failing the scan until reviewed (the intended behaviour). |
| **E. Distroless / other minimal base** | multi-stage rebuild on a different base | 282 (distroless python3-debian13) | Smaller surface and no shell, but **more** findings and Python 3.13. A separate migration decision, not an R5 fix. |
| (F. a general `apt-get upgrade` in the build) | one line | similar to A+B | Not reproducible: the image content depends on the build day. Rejected earlier (R2 chose the exact-version upgrade). Listed only for completeness. |

## 6. Recommendation

**A + C now, with D for the unfixed remainder, and B only for zlib1g until a base digest ships it:**

1. Re-pin to `python:3.12-slim@sha256:5e2bdb1b…` (Python 3.12.16, apt 3.0.4,
   ca-certificates deb13u1). Replace the R2 upgrade with a build-time check that the emSign G3
   certificate is absent.
2. Add an exact `--only-upgrade zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1` with a version
   `test`. Drop it at the next re-pin that ships it.
3. Remove pip from the final image. Optionally upgrade it before installing requirements, and
   consider `--require-hashes` for the build as a separate item.
4. After 1–3: **201 findings, 0 with a fix available**. Approve grouped 90-day exceptions for
   them (Owner + justification per package group), and set a re-pin/re-scan cadence that
   renews or removes them.
5. Keep distroless as a separate, later decision (it means Python 3.13 and doesn't lower the
   count).

Each step needs the usual verification on the rebuilt image: the full suite, CI checks,
`docker_smoke.sh`, the TLS trust-store tests and a security scan.

## 7. Limitations

- Counts depend on the Trivy DB of 2026-11-10 19:01 UTC. New Debian advisories appear daily.
- The refreshed digest is `linux/amd64` as resolved on 2026-11-11. The index digest covers all
  architectures, but only amd64 was scanned.
- `r5-experiment` was produced with `docker commit` from a throwaway container. It is evidence
  that the counts drop as predicted, not a build recipe.
- The application images were built from the working tree at the time, including other streams'
  uncommitted `app/` changes. That doesn't affect the OS or pip findings.
- Reachability of the 201 Debian findings was not analysed one by one.
