# M9c.3.3 — Security scanning (Backend)

Status: implemented and validated locally (2026-11-09). The CI workflow is
**prepared, not active** (`.github/prepared-workflows/security.yml`).
The Customer App has the same scanner (`docs/security_scanning.md` there).

## Files

| File | Purpose |
|---|---|
| `scripts/security/security_scan.py` | The scanner (standard library only; identical copy in the Customer App) |
| `scripts/security/install_tools.sh` | CI: installs the pinned scanners, checksum-verified |
| `scripts/security/tool-constraints.txt` | Exact versions of the pip-audit **tool** venv (not app dependencies) |
| `security/secret-allowlist.toml` | Reviewed, exact secret-scan findings that are not credentials |
| `security/vulnerability-exceptions.toml` | Approved, expiring vulnerability exceptions (none yet) |
| `.github/prepared-workflows/security.yml` | CI definition, inactive until moved to `.github/workflows/` |
| `docs/m9c3_3_dependency_remediation_task.md` | The separate remediation task (Owner decision 6) |

## Tools (pinned; Owner decisions 1–3)

| Tool | Version | Verified |
|---|---|---|
| Gitleaks | 8.30.1 | release checksum file + GitHub asset digest |
| pip-audit | 2.10.1 | PyPI, in its own venv |
| OSV-Scanner | 2.7.0 | release checksum file + GitHub asset digest |
| Trivy | 0.76.1 | release checksum file + GitHub asset digest |

Releases at least two weeks old were chosen (OSV-Scanner 2.7.1 was published on
the day of installation). The scanner refuses any other version. Docker Scout is
not used.

## Checks and policy

| Check | What | Fails when |
|---|---|---|
| `secrets` | Gitleaks default rules + `ecohomely-connection-url-password`, over every committable file (tracked + untracked-not-ignored), git-ignored files whose name marks a local secret (`.env*`, `*.pem`, `key.properties`, …; not inside `.venv`, `build`, …), and the full history (all refs) | any finding without an exact allowlist entry; an invalid allowlist |
| `python-deps` | pip-audit over every exact pin in `constraints.txt` (`--no-deps --disable-pip --strict`) | any advisory without a valid exception; any pin not audited |
| `image` | Trivy over a locally built image (`docker save`): Debian + Python packages, and secrets in the layers | any advisory without a valid exception; **any** secret in the image (no exceptions) |

**Secret allowlist** (Owner decision 4): an entry matches one value only — the
Gitleaks rule, the full SHA-256 of the exact value, and the exact files. No
wildcards, no paths, no rule-wide exclusions. Classes: `test-fixture`,
`documentation-placeholder`, `code-identifier`, and `public-identifier` (only
with `restrictions_verified = true`, `verified_by`, `verified_on` — decision 7).

**Vulnerability exceptions** (decision 5): advisory id (or alias) + package +
checks, justification, owner, approved_by, approved_on, expires (≤ 90 days
after approval). Placeholder, incomplete or expired entries fail the scan.
Each run writes `proposed-exceptions.toml` (templates with `<OWNER>`
placeholders, rejected if copied unchanged) — it is never an approval.

**Bypass resistance:** repository files cannot switch the scanners off. Gitleaks
runs with a generated config, an empty ignore file and `--ignore-gitleaks-allow`;
OSV-Scanner with an empty `--config`; Trivy with an empty `--ignorefile`. The
`--self-test` mode proves this on every run: a random token hidden behind a
hostile `.gitleaks.toml`, `.gitleaksignore` and `gitleaks:allow` must still be
reported.

**Redaction:** reports never contain a secret: a finding is rule, file,
line/commit and the first 12 hex of the value's SHA-256. Findings in git-ignored
local files (e.g. `.env`) record no hash at all. Before exiting, every report is
searched for the raw values; a hit deletes the report and exits 2. Trivy's
censored code lines are not kept.

Exit codes: 0 pass, 1 findings/policy failure, 2 tool or configuration error.

## Running locally

```bash
# tools installed outside the repository (see "Tools"); reports outside it too
python scripts/security/security_scan.py --tools-dir <TOOLS> --self-test
docker build -t ecohomely-api:ci .          # or scripts/ci/docker_smoke.sh
python scripts/security/security_scan.py --tools-dir <TOOLS> --reports-dir <OUT> --image ecohomely-api:ci
```

`<OUT>` must be outside the repository (enforced unless `CI=true`). Reports:
`SECURITY_REPORT.md`, `summary.json`, `secrets.json`, `*.findings.json`, the raw
pip-audit / Trivy JSON (vulnerability data only) and `proposed-exceptions.toml`.

## Results on 2026-11-09 (HEAD b369f1b + uncommitted work)

| Check | Result | Detail |
|---|---|---|
| secrets | **FAIL (1)** | 484 committable files + `.env`, 2 commits. 81 findings: 80 allowlisted exactly (18 reviewed values: 14 test fixtures, 2 documentation placeholders, 2 code identifiers); **1 genuine credential: the local development database password in the git-ignored `.env`** (never committed; not allowlistable). No credential in any committable file or in history. |
| python-deps | **FAIL (45)** | pillow 39, pyasn1 4, certifi 1, pytest 1 — see the remediation task |
| image | **FAIL (244)** | 244 distinct advisories from 246 Trivy records (Debian 194, Python packages 52; aliases merged) — CRITICAL 6, HIGH 78, MEDIUM 93, LOW 66, UNKNOWN 3; 0 secrets in layers |

These failures are the intended outcome of decisions 4–8 until the remediation
task is done or the Owner approves exceptions.

## Not verified (GitHub only)

The prepared workflow has never run: Linux tool installation on the runner,
`fetch-depth: 0` history scan, Docker build on the runner, artifact upload, job
summary, schedule. Verified locally instead: in a throwaway `python:3.12-slim`
container (repositories mounted read-only) `install_tools.sh` installed and
checksum-verified all four tools, a tampered checksum aborted with exit 3, and
the self-test and scans gave the same results as on Windows.
