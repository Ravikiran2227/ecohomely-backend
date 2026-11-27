# M9c.3.4 — Repository governance (Backend)

Status: **prepared, not active** (2026-11-09). GitHub activation is postponed
until all development work is complete. Nothing here has been applied to
GitHub: no repository, remote, ruleset, Dependabot or CODEOWNERS exists there.
The Customer App has the same governance in `docs/repository_governance.md`.

This document supersedes the required-check names and the branch-protection
outline in `phase2_10b_github_actions_setup_plan.md` §3 and
`phase2_10d_prepublication_review.md` §5.3 (Owner decision D12).

## Files

| File | Purpose | Active location (after activation) |
|---|---|---|
| `.github/prepared-governance/dependabot.yml` | Dependabot version updates | `.github/dependabot.yml` |
| `.github/prepared-governance/CODEOWNERS` | Code owners (role placeholders) | `.github/CODEOWNERS` |
| `.github/prepared-governance/pull_request_template.md` | PR template (D9) | `.github/pull_request_template.md` |
| `.github/prepared-governance/ruleset-main.interim.json` | `main` ruleset, single maintainer (D1) | GitHub ruleset (API or UI) |
| `.github/prepared-governance/ruleset-main.target.json` | `main` ruleset with independent review | GitHub ruleset, replaces the interim one |
| `.github/prepared-governance/ruleset-tags-create.json` | `v*` tags: release-owner-only creation | GitHub ruleset |
| `.github/prepared-governance/ruleset-tags-immutable.json` | `v*` tags: no update, no deletion | GitHub ruleset |
| `SECURITY.md` | Vulnerability reporting policy | root (already) |
| `.github/prepared-workflows/security.yml` | Security scan (M9c.3.3) | `.github/workflows/security.yml` |

GitHub reads none of the files in `.github/prepared-governance/` or
`.github/prepared-workflows/`, so publishing the repository activates nothing.
`SECURITY.md` is informational only.

## Branch protection

A ruleset on the default branch (`main`). Two versions are prepared because an
approval by an *independent* reviewer needs a second person (D1: none
identified yet). A one-person repository cannot satisfy "1 approval" or
"code-owner review" — GitHub never counts an author's own approval — so the
target ruleset would block every merge.

| Rule | Interim (apply first) | Target (after a second reviewer exists) |
|---|---|---|
| Pull request required; direct pushes blocked | yes | yes |
| Required approvals | 0 | **1** |
| Stale approvals dismissed on a new push | yes | yes |
| Code-owner review | no (impossible alone) | **yes** |
| Most recent push approved by someone else | no (impossible alone) | **yes** |
| All conversations resolved | yes | yes |
| Required checks pass; branch up to date (strict) | yes | yes |
| Force pushes (`non_fast_forward`) | blocked | blocked |
| Branch deletion | blocked | blocked |
| Merge method | squash only | squash only |
| Linear history | required | required |
| Emergency bypass (D7) | repository **Admin** role only, *pull request mode*: the Owner may merge a PR that fails a rule; direct pushes stay blocked | same |
| Signed commits (D8) | not required (optional later: add `{ "type": "required_signatures" }`) | same |

Required status checks (the job `name:` values in `.github/workflows/ci.yml`;
GitHub matches the check name exactly):

| Check | Workflow | Required |
|---|---|---|
| `tests, migrations and configuration` | backend-ci | from activation |
| `container image build and runtime smoke test` | backend-ci | from activation |
| `secrets, dependencies and image` | backend-security | **later** (D3): after remediation R1–R5 (`m9c3_3_dependency_remediation_task.md`) and the Customer Firebase API-key restriction verification. Until then it runs and reports but does not block. |

To make the security check required (D3), add to the ruleset's
`required_status_checks`:
`{ "context": "secrets, dependencies and image", "integration_id": 15368 }`.

Notes:
- `integration_id` 15368 is the GitHub Actions app, so only Actions can
  satisfy the check (NOT VERIFIED until applied).
- A check can be selected as required only after it has reported once.
  Renaming a job silently breaks the requirement: change the ruleset in the
  same PR.
- Client-app checks cannot be required here: GitHub required checks are per
  repository. The cross-repository link is the planned contract gate
  (`phase2_10b_github_actions_setup_plan.md` §4; release gate in
  `staging_runbook.md` §6).
- Repository settings to match: allow **squash merging only**; "Allow
  auto-merge" off; "Automatically delete head branches" on.

### Release tags

Two rulesets on `refs/tags/v*` (one ruleset cannot exempt the release owner
from creation but not from deletion):

- `ruleset-tags-create.json`: only bypass actors may create `v*` tags. The
  bypass actor is the repository **Admin** role, so `<RELEASE_OWNER>` must
  hold the Admin role (or, in an organisation, replace it with a team actor).
- `ruleset-tags-immutable.json`: no one may update (move) or delete a `v*`
  tag; there is no bypass. A wrong tag is fixed with a new version.

## Pull-request policy

Every change reaches `main` through a pull request using the template in
`.github/prepared-governance/pull_request_template.md`. Each PR states:

1. summary and purpose; 2. change type; 3. testing evidence (commands and
results; "NOT VERIFIED" for checks not done); 4. security impact; 5. dependency
changes; 6. database migration details (single head, upgrade and downgrade on
disposable PostgreSQL 16, offline SQL reviewed, backward compatibility, deploy
order, existing migrations untouched); 7. rollback plan; 8. release impact;
9. required approvals.

Squash merge only, so `main` has one commit per PR. A PR is merged only when
all required checks are green and all conversations are resolved. Until a
second reviewer exists (D1) the Owner self-reviews against the template; the
bypass is for emergencies, not routine merges.

## CODEOWNERS

`.github/prepared-governance/CODEOWNERS` uses role placeholders (D10):

| Placeholder | Role | Paths |
|---|---|---|
| `<OWNER>` | product owner, maintainer | default (`*`), `app/`, `tests/`; with security: dependencies, CI, security |
| `<SECURITY_OWNER>` | dependency, CI and security review | `requirements.txt`, `requirements-dev.txt`, `constraints.txt`, `.github/`, `scripts/ci/`, `scripts/security/`, `security/`, `SECURITY.md`, `.env.example`, `.gitignore`, CI/security/governance docs |
| `<DB_OWNER>` | Alembic migrations | `alembic/`, `alembic.ini` |
| `<RELEASE_OWNER>` | Docker and deployment | `Dockerfile`, `.dockerignore`, `deploy/`, `docs/staging_runbook.md` |

**Placeholders must be replaced with real GitHub usernames or teams before
activation.** None has been invented. An unresolved owner is ignored by GitHub
without failing anything, so code-owner review would silently not apply.
With several owners on one line, any one of them can approve. Models in
`app/*/models.py` change together with a migration, so the migration file
brings in `<DB_OWNER>`.

## Dependabot

`.github/prepared-governance/dependabot.yml` (D4, D5, D6, D11):

| Ecosystem | Directory | Schedule | Open PR limit | Grouping / scope |
|---|---|---|---|---|
| `pip` | `/` | Monday 04:00 Asia/Kolkata | 3 | minor + patch in one PR; each major alone |
| `docker` | `/` | Monday 04:00 Asia/Kolkata | 1 (one base image) | digest refresh of `python:3.12-slim` only; Python minor/major ignored |
| `github-actions` | `/` | Monday 04:00 Asia/Kolkata | 2 | minor + patch in one PR; each major alone |

- 14-day cooldown on all three (**NOT VERIFIED**: GitHub validates the file
  only after activation; if it rejects `cooldown` for an ecosystem, remove it
  there and record that here).
- No automatic merging: there is no auto-merge workflow, "Allow auto-merge" is
  off, Actions may not approve PRs, and every Dependabot PR needs the required
  checks and the normal review. Dependabot only proposes changes.
- **`constraints.txt` discovery limitation (D4, option B).** Dependabot reads
  `requirements.txt` and `requirements-dev.txt`. The installed versions are
  pinned in `constraints.txt`, which no requirements file references (it is
  passed as `-c constraints.txt` on the command line in CI and the
  `Dockerfile`), so Dependabot is not expected to find or update it (NOT
  VERIFIED). Consequences:
  - its pip PRs will mostly propose widening ranges in `requirements*.txt`
    (e.g. a new major outside `<N` bounds), not refreshing installed pins;
  - such a PR fails `tests, migrations and configuration` if the result is
    inconsistent with `constraints.txt` (`scripts/ci/check_constraints.py`),
    and must then be completed by hand;
  - installed pins are refreshed through the weekly security scan (pip-audit on
    `constraints.txt`), Dependabot alerts and reviewed remediation PRs.
  - Option A (later, as an approved dependency change): add
    `-c constraints.txt` to `requirements.txt` so Dependabot can discover it;
    verify on GitHub before relying on it. `requirements.txt` and
    `constraints.txt` were **not** changed in M9c.3.4.
- Docker: digest refreshes pull in Debian and Python patch fixes (remediation
  R5). Each is rebuilt and smoke-tested by `backend-ci` and should be checked
  with the image scan. A Python minor change (e.g. 3.13) is a separate decision.
- Dependabot only reads `.github/workflows/`: activate the security workflow
  before Dependabot, or its action pins are not updated.
- Dependabot **alerts** and **security updates** are repository settings,
  enabled at activation (step 2); security-update PRs follow the same review.

## Security requirements

- Secret, dependency and image scanning: `m9c3_3_security_scanning.md`. New or
  unapproved findings fail; the secret allowlist is exact; vulnerability
  exceptions expire within 90 days. Image secrets are never excepted.
- CI: read-only token, actions pinned to full commit SHAs, no secrets in
  `pull_request` workflows, timeouts on every job, disposable databases only
  (`m9c3_2_backend_ci.md`).
- Repository settings at activation: Actions allow-list (GitHub-created
  actions only, plus `actions/create-github-app-token` if the contract gate
  uses an App), full-SHA pinning required where offered, default workflow
  token read-only, Actions may not create or approve PRs, fork-PR workflows
  off; secret scanning and push protection where the plan provides them
  (private repositories may need GitHub Secret Protection).
- Vulnerability reports: `SECURITY.md`; GitHub private vulnerability
  reporting enabled at activation.

## Release approval

1. A release candidate is a squash-merged `main` commit with all required
   checks green and the release gate passed (`staging_runbook.md` §6: the full
   suite with the cross-repository contract check mandatory).
2. Every migration in the release has `<DB_OWNER>` approval and a reviewed
   offline SQL report (`migrations_offline.sql` from `backend-ci`).
3. The `<RELEASE_OWNER>` creates the `v<version>` tag (only that role can;
   tags are immutable).

## Artifact verification

- The image is built from the tagged commit with the pinned base digest and
  `constraints.txt`; `backend-ci` has run the runtime smoke test on the same
  `Dockerfile`.
- The image is scanned (`scripts/security/security_scan.py --image …`); every
  remaining finding has an approved, unexpired exception; no secret is in the
  layers.
- The image digest (`sha256:…`) is recorded in the release record; deployments
  reference the digest, never a mutable tag.

## Deployment authorization

- Nothing deploys automatically today: no workflow pushes an image, logs in to
  a registry or deploys.
- A future deploy workflow is a separate, approved change. It uses protected
  GitHub environments `staging` and `production`: the Owner as required
  reviewer, deployment from `v*` tags (production) only, Azure access through
  **OIDC federation** (no stored cloud secret), secrets scoped to the
  environment.
- Order: staging first, smoke tests and evidence-storage verification
  (`staging_runbook.md` §5–6), then the Owner's explicit approval of
  `production`. Rollback follows `staging_runbook.md` §7 (previous revision;
  schema forward fix preferred).

## GitHub activation checklist

Do not perform these until the Owner approves activation.

1. **Create the private repository** (D2): `ecohomely-backend`, no
   README/licence/.gitignore generated by GitHub.
2. **Configure visibility and settings:** private; squash merge only; auto-merge
   off; delete head branches; Actions settings and security settings above;
   Dependabot alerts on; private vulnerability reporting on.
3. **Add the approved remote** (`origin`); check `git remote -v`.
4. **Approve the baseline commits:** grouped commits with explicit paths
   (`phase2_10d_prepublication_review.md`), full secret scan of the staged
   tree and history first. `.env` must stay untracked.
5. **Push the approved branch** (`main` only).
6. **Activate Dependabot:** `git mv .github/prepared-governance/dependabot.yml
   .github/dependabot.yml` in a PR — after step 10. Confirm GitHub accepts
   the file (Insights → Dependency graph → Dependabot) and record whether it
   discovered `constraints.txt`.
7. **Replace the CODEOWNERS placeholders** with real accounts, confirm no `<`
   remains, `git mv` it to `.github/CODEOWNERS`, and check GitHub reports no
   invalid line. Replace `<SECURITY_CONTACT>` in `SECURITY.md`. Move the PR
   template to `.github/pull_request_template.md` (replace its role
   placeholders).
8. **Apply branch protection:** `ruleset-main.interim.json` (or `target` once
   a second reviewer has write access) and both tag rulesets, after step 9 has
   reported every required check once:
   `gh api -X POST repos/<OWNER_ACCOUNT>/<REPO>/rulesets --input <file>`.
9. **Activate CI:** `.github/workflows/ci.yml` runs on the first push; confirm
   both jobs pass.
10. **Activate security workflows:** `git mv
    .github/prepared-workflows/security.yml .github/workflows/security.yml`;
    it is required only after D3's conditions are met.
11. **Verify required check names** in the ruleset match the reported check
    runs exactly.
12. **Test the PR flow** with a throwaway PR: a failing check blocks the
    merge; an unresolved conversation blocks; a new push dismisses an
    approval; only squash is offered; a direct push and a force push to `main`
    are rejected; `main` cannot be deleted; a `v*` tag cannot be moved or
    deleted; (target ruleset) code-owner review is requested, including
    `<DB_OWNER>` for a migration.

## Outstanding owner decisions

| # | Decision | Status |
|---|---|---|
| D1 | Independent reviewer | **Open** — interim ruleset until one has write access |
| D3 | Security check required | After R1–R5 and Firebase key verification |
| D4 | `constraints.txt` discovery | Option B now; option A is a later dependency change |
| D7 | Emergency bypass | Owner (Admin role) only, PR mode |
| D8 | Signed commits | Optional; not required initially |
| D10 | Real accounts for `<OWNER>`, `<SECURITY_OWNER>`, `<RELEASE_OWNER>`, `<DB_OWNER>` | **Open** |
| — | `<SECURITY_CONTACT>` in `SECURITY.md` | **Open** |
| — | Python minor upgrade of the base image (ignored by Dependabot) | **Open**, separate decision |
| — | GitHub plan for private repositories: rulesets, CODEOWNERS enforcement and push protection on private repositories need a paid plan (Pro/Team or above) | **Open** (NOT VERIFIED) |

## Not verified (needs GitHub)

Ruleset JSON acceptance by the API (`allowed_merge_methods`,
`integration_id`, the `RepositoryRole` Admin id 5 bypass on a personal
account), Dependabot file acceptance including `cooldown` and the Docker
`ignore`, discovery of `constraints.txt`, CODEOWNERS resolution, and
required-check matching. Locally validated: YAML/JSON syntax, structure,
placeholders, check names against the workflows, secret scan.
