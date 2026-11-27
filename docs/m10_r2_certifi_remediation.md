# M10 / R2 — certifi and OS certificate trust remediation

Status: **implemented locally, awaiting Owner review** (2026-11-10). Nothing was
committed, pushed, deployed or published. Task source:
`docs/m9c3_3_dependency_remediation_task.md` (R2).

## 1. Vulnerability

- **Advisory:** GHSA-6q48-6c7w-9gw2 / PYSEC-2026-4320 (no CVE). CVSS 4.0 9.1; Trivy: CRITICAL.
  - Affected: certifi `>= 2019.03.09, < 2026.10.18`.
- **Cause:** eight eMudhra intermediate CA certificates chaining to
  **emSign ECC Root CA - G3** had compromised private keys and were revoked. Anyone holding one
  of those keys could issue a valid-looking certificate for any hostname; with an on-path
  position they could intercept or modify TLS traffic.
  - SHA-256 of the root: `86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b`.
- **certifi fix history:**

  | Version | emSign roots |
  |---|---|
  | 2026.10.18 | all four removed |
  | 2026.10.19 | G1, C1, C3 restored (the advisory recommends "2026.10.19 or later") |
  | 2026.10.23 | also drops C1 and C3; only G1 remains (upstream states no reason) |

- **Debian DSA-6572-1** (2026-10-20) is the same incident for the OS store. `ca-certificates`
  `20250419+deb13u1` removes G3 and "Comodo AAA Services root".

## 2. The two trust stores

The backend has no custom TLS configuration: no `SSLContext`, `verify=`,
`connection_verify`, CA environment variable or `truststore`. Which store a
connection trusts depends on the HTTP library:

| Store | Used by | Backend paths |
|---|---|---|
| **certifi** bundle (`certifi.where()`) | `requests` (`DEFAULT_CA_BUNDLE_PATH`), `httpx` (`create_ssl_context`) | Firebase ID-token certificate fetch (google-auth → CacheControl → requests); Azure Blob and Azure Identity (azure-core → requests); msal |
| **OS** trust store (Python's default SSL context; in the image Debian `/etc/ssl/certs/ca-certificates.crt`) | stdlib `urllib` | Entra JWKS (`PyJWKClient`, `app/auth/entra.py`); evidence ops probe (`app/evidence/ops.py`) |

Both stores contained G3 before R2. Fixing certifi alone would have left the
Entra JWKS fetch trusting it. Owner decision 6: the trust architecture is unchanged.
No client was redirected from one store to the other.

## 3. Remediation

| Change | Before | After |
|---|---|---|
| `constraints.txt` | `certifi==2026.7.22` | `certifi==2026.10.23` |
| `requirements.txt` | (certifi not declared) | `certifi>=2026.10.23,<2027` |
| Dockerfile | base image `ca-certificates 20250419` | targeted `apt-get install --only-upgrade ca-certificates=20250419+deb13u1` |

- **The Dockerfile change** runs as root, before the app user is created.
  - It fails the build if the installed version differs or the G3 certificate is still installed.
  - It removes the apt lists, does no general upgrade, and leaves the 5 other upgradable Debian packages for R5.
- **Package availability** was verified before the change, from the pinned base image:
  - candidate `20250419+deb13u1` from `trixie-security`, package SHA-256 `c10585ac…`;
  - the simulated install upgraded exactly one package.
- **R5 overlap:** when the base image is refreshed to one that ships the fixed package, the `RUN`
  line becomes redundant and can go. The tests stay.

Result in the image (`ecohomely-api:r2`):

| Store | Roots | G3 | emSign roots left |
|---|---|---|---|
| certifi 2026.10.23 | 118 (was 121) | absent | G1 |
| Debian `ca-certificates 20250419+deb13u1` | 148 (was 150) | absent | G1, C1, C3 (unaffected per the advisory) |

Package changes from the R1 image: dpkg differs only in `ca-certificates`, and pip differs only
in `certifi`. The image still runs as uid 10001.

## 4. Tests — `tests/test_tls_trust_store.py` (43)

- **Store contents:**
  - certifi is the pinned version (≥ 2026.10.23), and `requirements.txt` carries the floor;
  - the G3 fingerprint is absent from certifi, from Python's default SSL context and from the OS PEM store;
  - the Google/Microsoft/Azure roots (GTS R1/R4, DigiCert Global G2/G3, Microsoft RSA/ECC 2017)
    remain in certifi and in the OS store (the OS-store check runs on Linux only; Windows has no PEM store file);
  - the Dockerfile pins the fixed package and sets no CA override variable.
- **Client wiring:**
  - `requests` uses `certifi.where()`;
  - `httpx`'s default context holds exactly the certifi roots;
  - `urllib`'s default context equals the OS store;
  - the app's `PyJWKClient` has no custom SSL context;
  - no code under `app/` disables or redirects verification.
- **Behaviour against a TLS server on 127.0.0.1**, with a throwaway CA generated in the test,
  for `requests`, `httpx`, `urllib` and `PyJWKClient`:
  - a valid certificate is accepted only when its CA is supplied explicitly;
  - the default stores reject the unknown CA;
  - a different CA, an expired certificate and a wrong-hostname certificate are rejected;
  - the app's Entra key resolver answers `StaffAuthUnavailable` for an untrusted JWKS server,
    and the ops probe raises.
- No external host is contacted.

Results:
- **Windows venv:** 42 passed, 1 skipped (the OS PEM store test).
- **Linux, R2 image:** 43 passed (pytest installed in a throwaway container from the image; the image is unchanged).
- **Linux, old R1 image:** **3 failed** (certifi version, G3 in certifi, G3 in the OS store).
  This shows the tests detect the vulnerable state.

## 5. Verification

| Check | Result |
|---|---|
| Full suite (Windows venv, disposable PostgreSQL 16) | **2903 passed, 14 skipped, 0 failed** (1:01:19). R1 baseline: 2861 passed, 13 skipped. The difference is the 43 new TLS tests (42 passed, 1 Windows skip) |
| CI checks: constraints, offline migrations, config profiles, migration drift, PostgreSQL coverage | all exit 0; drift: NO DRIFT at `0023_append_only_audit`; pg coverage RESULT: OK (2917 tests) |
| `pip check` / `scripts/ci/check_constraints.py` | no broken requirements / CONSISTENT (72 pins); the venv changed only certifi |
| certifi bundle | SHA-256 `2ef52ad5…`, identical to the PyPI 2026.10.23 wheel |
| Firebase, Entra, Azure and auth tests + TLS tests | 293 passed, 19 skipped (PostgreSQL variants run in the full suite; live Azure is opt-in) |
| `docker build` | OK, `ecohomely-api:r2`; build-time checks passed |
| `scripts/ci/docker_smoke.sh` | RESULT: OK (existing warning: image Python 3.12.15 vs CI 3.12.4) |
| pip-audit 2.10.1 | **5** (was 6): pyasn1 ×4 (R3), pytest ×1 (R4, development only); certifi gone |
| Trivy 0.76.1 | **201** (was 203), **CRITICAL 0** (was 1). Removed: certifi GHSA-6q48-6c7w-9gw2 and ca-certificates DSA-6572-1; nothing added. Remaining: Debian 193 (R5), pip 6 (R5), pyasn1 4 (R3) |

The overall scan still **FAILS** by design until R3–R5 are done.

## 6. Remaining limitations

- **Reproducibility:** the targeted upgrade fetches from `deb.debian.org` at build time, so the
  layer depends on that repository serving `20250419+deb13u1`. The build fails rather than
  substituting another version. A refreshed base image (R5) removes the need.
- **Other environments:** the OS-store tests check the environment they run in. In CI that is
  the GitHub runner's store; if its `ca-certificates` still held G3, the test would fail there,
  correctly flagging that runner. Developers on Windows depend on the Windows root store, which
  did not contain G3 on the machine used for this task.
- **Revoked intermediates:** removing the root is the defence. Neither store checks revocation
  (no CRL/OCSP), as before.
- **Upstream reason:** certifi 2026.10.23's removal of emSign C1 and C3 is unexplained upstream.
  None of our endpoints chain to emSign; this is based on the known issuers of Google, Microsoft
  and Azure endpoints, not on live handshakes, which were out of scope.
- **Future bundles:** `<2027` allows future certifi bundles. Upgrades remain a reviewed
  constraints change (Dependabot, M9c.3.4).
