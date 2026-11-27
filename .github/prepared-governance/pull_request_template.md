<!--
M9c.3.4 Backend pull request template — PREPARED, NOT ACTIVE.
Activation (checklist step 7, docs/m9c3_4_repository_governance.md):
  git mv .github/prepared-governance/pull_request_template.md .github/pull_request_template.md
Fill in every section. Write "None" or "N/A — reason" instead of deleting one.
Never paste a secret, key, token, password, connection string or personal data
into a pull request.
-->

## 1. Summary and purpose

<!-- What changes and why. Link the milestone, issue or Owner decision. -->

## 2. Change type

- [ ] Feature / API change
- [ ] Bug fix
- [ ] Refactor (no behaviour change)
- [ ] Database migration
- [ ] Dependency update
- [ ] CI, security or governance configuration
- [ ] Docker or deployment configuration
- [ ] Documentation only

## 3. Testing evidence

<!-- Commands run and their results (counts of passed / failed / skipped). -->

- [ ] `python -m pytest -q -rs` with `ECOHOMELY_TEST_POSTGRES_URL` set to a disposable `ecohomely_test*` / `ecohomely_e2e*` database on loopback (no PostgreSQL test skipped) — result:
- [ ] `python scripts/ci/check_constraints.py` and `python -m pip check`
- [ ] Migration change: `python scripts/ci/check_migrations_offline.py` and `python scripts/ci/check_migration_drift.py`
- [ ] Configuration change: `python scripts/ci/check_config_profiles.py`
- [ ] Docker change: `bash scripts/ci/docker_smoke.sh`
- [ ] Tests added or changed for this change (list them):
- [ ] API change: contract fixtures regenerated and the client apps' contract tests checked
- Checks that were **not** done (write "NOT VERIFIED"):

## 4. Security impact

- [ ] No secret, key, token, password, connection string or personal data is added (the Gitleaks scan passes or every finding is explained)
- [ ] Authentication, authorization, roles or data access changed — explain:
- [ ] New or changed endpoint, input validation, file upload or outbound call — explain:
- [ ] Personal data stored, logged or exposed differently — explain:
- [ ] `security/secret-allowlist.toml` or `security/vulnerability-exceptions.toml` changed — each entry has its justification, owner and (for exceptions) expiry
- [ ] None of the above

## 5. Dependency changes

- [ ] None
- [ ] `requirements*.txt` / `constraints.txt` changed — package, old → new version, why, changelog reviewed; both files kept consistent
- [ ] Major version update (reviewed on its own, never grouped)
- [ ] Base image digest changed — rebuilt, smoke-tested, image scan reviewed
- [ ] GitHub Action pin changed — SHA verified against the upstream tag

## 6. Database migration details

- [ ] No migration
- [ ] New Alembic revision — file:
  - [ ] Exactly one head; upgrade **and** downgrade tested on a disposable PostgreSQL 16 database
  - [ ] Offline SQL reviewed (locks, table rewrites, index builds, data volume)
  - [ ] Backward compatible with the currently deployed code (expand/contract), or the deploy order is stated:
  - [ ] Data migration / backfill and its duration:
  - [ ] Existing migrations are not edited

## 7. Rollback plan

<!-- How to undo: reactivate the previous Container Apps revision / image digest; whether the schema stays backward compatible; whether the migration can be downgraded (a forward fix is preferred); data that cannot be restored; configuration and feature flags. See docs/staging_runbook.md §7. -->

## 8. Release impact

- [ ] None
- [ ] Changes the deployed image (application code, dependencies, Dockerfile)
- [ ] New or changed configuration / environment variable — documented in `.env.example` and the runbook, set in staging and production before deploy
- [ ] Requires a coordinated client-app release

## 9. Required approvals

- [ ] Code-owner approval for every protected path (`.github/CODEOWNERS`)
- [ ] `<DB_OWNER>` approval: any Alembic migration
- [ ] `<SECURITY_OWNER>` approval: dependency, CI or security changes
- [ ] `<RELEASE_OWNER>` approval: Docker or deployment changes
- [ ] `<OWNER>` approval: API behaviour or release-bound changes
- [ ] All review conversations resolved; all required checks green
