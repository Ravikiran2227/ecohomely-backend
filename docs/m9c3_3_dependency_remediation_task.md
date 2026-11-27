# Remediation task (from M9c.3.3): vulnerable backend dependencies and base image

Status: **OPEN — R1 and R2 closed (M10, Owner-approved); R3 and R4 implemented (M10,
awaiting Owner review); R5 investigated (M10, awaiting Owner decision).** Created by M9c.3.3 (2026-11-09) as a separate
task by Owner decision 6. M9c.3.3 changed no dependency, constraint, Dockerfile
or base image. Until this task (or approved, time-limited exceptions in
`security/vulnerability-exceptions.toml`) is complete, the backend security scan
fails on the findings below, by design.

Source: `scripts/security/security_scan.py` run on 2026-11-09 — pip-audit 2.10.1
over `constraints.txt`; Trivy 0.76.1 (DB updated 2026-11-09 12:54 UTC) over
`ecohomely-api:ci` (`sha256:38d6d28f7ea5…`, Debian 13.7).

## R1 — Pillow 12.3.0 → 13.x (HIGH priority)

> **M10/R1 (2026-11-09): closed (Owner-approved).** Pillow
> 13.0.0 (`pillow>=13,<14`, pinned `pillow==13.0.0`) plus pre-decode limits
> and a decode concurrency limit in `app/evidence/processing.py`. Details,
> evidence and the remaining limitations: `docs/m10_r1_pillow_remediation.md`.
>
> **Correction to the reachability note below.** The M10/R1 investigation
> found the JPEG decoder heap overflow (CVE-2026-112403 /
> GHSA-8g5g-8vmr-9782) **not reachable**: it needs `draft()`/`thumbnail()`
> downscaling, which this code never requests. The two advisories that WERE
> reachable, and were confirmed with local synthetic samples against Pillow
> 12.3.0, are the APNG background-disposal allocation (CVE-2026-112399 /
> GHSA-5xm2-6676-qcp9: a 126-byte file committed ≈ 750 MB) and the repeated
> EXIF header parsing reached through PNG `eXIf` + `exif_transpose`
> (PYSEC-2026-4342 / CVE-2026-96643: a 2 MB file took 136 s of CPU). The
> JPEG comment/ICC write path is not reachable either (the re-encoded image
> carries neither). The original text is kept below for the record.

- 39 advisories (pip-audit) / 41 (OSV), all fixed only in **13.0.0**;
  Trivy rates 5 CRITICAL and 23 HIGH.
- `requirements.txt` pins `pillow>=12,<13`: the fix is a **major upgrade** and
  needs the bound changed.
- Exposure: Pillow decodes **untrusted worker-uploaded photos**
  (`app/evidence/processing.py`). Mitigations already in place: only the JPEG
  and PNG decoders are reachable (signature check + `Image.open(...,
  formats=[...])`), a size cap, decompression-bomb warnings as errors, full
  re-encode to JPEG. Still plausibly reachable: the JPEG decoder heap overflow
  (CVE-2026-112403 / GHSA-8g5g-8vmr-9782), PNG eXIf quadratic parsing, APNG
  disposal allocation, EXIF handling, JPEG comment/ICC write path.
- Work: raise the bound to `<14`, pin 13.x in `constraints.txt`, run the full
  suite including the evidence-processing tests, rebuild and smoke-test the
  image, re-run the security scan.

## R2 — certifi 2026.7.22 → 2026.10.18 (MEDIUM-HIGH)

> **M10/R2 (2026-11-10): closed (Owner-approved).**
> - **certifi:** `certifi==2026.10.23`, with the new floor `certifi>=2026.10.23,<2027` in
>   `requirements.txt`. The advisory recommends 2026.10.19 or later; 2026.10.18 removed every emSign root.
> - **OS trust store:** the M10/R2 investigation found that the image's Debian store also
>   contained the compromised root, and stdlib `urllib` trusts that store (Entra JWKS, evidence ops).
>   The Dockerfile now upgrades only `ca-certificates` to `20250419+deb13u1`
>   (DSA-6572-1, pulled forward from R5 below).
> - **Tests:** `tests/test_tls_trust_store.py`.
> - **Details:** `docs/m10_r2_certifi_remediation.md`.

- GHSA-6q48-6c7w-9gw2 / PYSEC-2026-4320 (Trivy: CRITICAL): the bundle trusts
  emSign roots whose intermediate keys were compromised. Used by every outbound
  TLS call (Firebase certificate fetches, Azure).
- Within the current range (certifi is unbounded in requirements): only
  `constraints.txt` changes.

## R3 — pyasn1 0.6.4 → 0.6.5 (MEDIUM)

> **M10/R3 (2026-11-10): implemented, awaiting Owner review.**
> - **pyasn1:** `pyasn1==0.6.5`, with the new floor `pyasn1>=0.6.5,<0.7` in
>   `requirements.txt`. pyasn1-modules stays 0.4.2.
> - **Reachability correction:** the M10/R3 investigation found the four advisories **not
>   reachable**. google-auth imports pyasn1 only in `crypt/_python_rsa.py`, which is used only
>   for key objects of the pure-Python `rsa` package. That package is not installed, so Firebase
>   certificates are parsed with `cryptography`, and no pyasn1 module is loaded at runtime.
> - **Tests:** `tests/test_pyasn1_hardening.py`, including a runtime reachability guard.
> - **Details:** `docs/m10_r3_pyasn1_remediation.md`.

- 4 advisories (CVE-2026-119194…119197, HIGH): quadratic-time decoding DoS.
  Reached through google-auth (`pyasn1-modules`, `pyasn1>=0.6.1,<0.7`).
- Within the current range: only `constraints.txt` changes.

## R4 — pytest 8.4.2 → 9.0.3 (LOW, development only)

> **M10/R4 (2026-11-11): implemented, awaiting Owner review.**
> - **pytest:** `pytest==9.0.3`, with the bound `pytest>=9.0.3,<10` in `requirements-dev.txt`.
>   No other pin changed, and no plugin is installed.
> - **Compatibility:** no test or conftest change was needed. 0 pytest deprecation errors.
> - **pip-audit:** 0 advisories (was 1).
> - **Suite without PostgreSQL:** 28 failures. All come from another stream's in-progress
>   migration 0024, and they reproduce identically on pytest 8.4.2.
> - **Open:** a full PostgreSQL run.
> - **Details:** `docs/m10_r4_pytest_remediation.md`.

- GHSA-6w46-j5rx-g56g / CVE-2025-71176: tmpdir handling on shared machines.
  Not in the image. `requirements-dev.txt` pins `pytest>=8,<9`: a major upgrade.

## R5 — base image packages (Debian 13.7 in `python:3.12-slim@sha256:a6e34c…`)

> **M10/R5 (2026-11-11): investigated, awaiting Owner decision. Nothing changed.**
> Scanned with the Trivy DB of 2026-11-10: the image has 212 findings.
>
> | Option | Change | Findings after |
> |---|---|---|
> | Re-pin | `python:3.12-slim@sha256:5e2bdb1b…`: Python 3.12.16, apt 3.0.4, liblzma5 deb13u2, ca-certificates 20250419+deb13u1, which makes the R2 `RUN` line redundant | 208 |
> | + targeted upgrade | `zlib1g` (still unfixed in the refreshed base) | 207 |
> | + pip removed | removing pip 25.0.1, the base image's bundled pip and the source of all 6 pip findings, from the final image | **201**, none with a fix available |
>
> - **Recommendation:** those three steps, plus time-limited exceptions for the 201 findings.
> - **Distroless:** python3-debian13 is Python 3.13 and shows 282 findings, so it is not
>   recommended as the R5 fix.
> - **Details:** `docs/m10_r5_base_image_investigation.md`.

- 194 Debian findings (of 244 distinct image advisories): 6 with a fix available (HIGH: apt / libapt-pkg
  CVE-2026-109518, zlib1g CVE-2026-76844; ca-certificates DSA-6572-1), the rest
  without a Debian fix yet (HIGH 47, MEDIUM 74, LOW 65).
- M10/R2 already fixed ca-certificates DSA-6572-1 with a targeted Dockerfile
  upgrade. A refreshed base image that ships `20250419+deb13u1` or later makes
  that `RUN` line redundant; remove it then, and keep the trust-store tests.
- The fix is a refreshed base-image digest (Owner decision 8 kept the
  Dockerfile unchanged in M9c.3.3). Re-pinning also moves the image's Python
  patch level (3.12.15 today; CI pins 3.12.4 — M9c.3.2 finding).
- Unfixed Debian findings need an Owner policy: time-limited exceptions, or a
  smaller base (e.g. distroless) as a separate decision.

## Done when

- `python scripts/security/security_scan.py ... --image <rebuilt image>`
  reports no failing `python-deps` advisory, and every remaining `image`
  finding has an approved, unexpired exception;
- the full test suite, migration checks and Docker smoke test
  (`scripts/ci/`) pass on the new versions.
