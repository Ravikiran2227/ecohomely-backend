# M9c.3.2 — Backend CI

Status: implemented and validated locally (2026-11-09). Not yet run on GitHub:
the repository is not published (publishing is a later milestone).

Workflow: `.github/workflows/ci.yml` (`backend-ci`). Scripts: `scripts/ci/`.
Every check is a script, so a developer runs exactly what CI runs.

## What CI checks

### Job `test` — tests, migrations and configuration (ubuntu-24.04, 105 min; the suite took 53 min on a local Windows machine, so the pytest step allows 80)

| Step | Command | Fails when |
|---|---|---|
| Python pin | `python -c ...` | interpreter is not exactly **3.12.4** |
| Install | `pip install -r requirements-dev.txt -c constraints.txt` | resolution fails |
| `pip check` | `python -m pip check` | installed packages are incompatible |
| Constraints consistency | `scripts/ci/check_constraints.py` | a pin violates a requirement specifier; a requirement has no pin; something installed is unpinned or differs from its pin; a pin is not installed (platform-only pins excepted) |
| Offline migrations | `scripts/ci/check_migrations_offline.py --sql-out ci-reports/migrations_offline.sql` | not exactly one head / one base; a merge or branch point; a file in `alembic/versions` outside the history; offline DDL rendering fails or does not record the head. **No database connection.** |
| config_check | `scripts/ci/check_config_profiles.py` | the development or staging-shaped profile is refused, or a deliberately broken staging profile (`FORWARDED_ALLOW_IPS=*`; the development Firebase project) is accepted, or output contains the database URL/password |
| PostgreSQL drift | `scripts/ci/check_migration_drift.py --expect-major 16` | server is not PostgreSQL 16; after `upgrade head` the schema differs from the ORM models; `downgrade base` leaves tables; re-upgrade differs |
| Test suite | `pytest -q -p no:cacheprovider -rs --junitxml=ci-reports/pytest-junit.xml` | any test fails |
| PostgreSQL coverage | `scripts/ci/check_pg_coverage.py ci-reports/pytest-junit.xml --min-tests 2700` | a test skipped because `ECOHOMELY_TEST_POSTGRES_URL` was unavailable; fewer than 2700 tests in the report |

Reports (artifact `backend-test-reports`, 14 days): `pytest-junit.xml`,
`pytest-summary.txt`, `migrations_offline.sql`. The test counts also appear in
the job summary.

`--min-tests 2700` is a floor against a partial collection (2,787 tests on
2026-11-09). Lower it deliberately if tests are removed.

### Job `image` — container build and runtime smoke test (ubuntu-24.04, 20 min)

`scripts/ci/docker_smoke.sh` (artifact `backend-image-smoke-log`, 14 days):

1. `docker build --pull -t ecohomely-api:ci .` with the existing `Dockerfile`.
   **Never pushed**: no login, registry or push step exists.
2. Non-root: image `USER` is `10001`; `id -u` is `10001` in a one-off container
   and in the running API container.
3. Image Python version is reported; a difference from 3.12.4 is a WARNING
   (the base image is not changed by CI).
4. `/app` holds only `alembic alembic.ini app constraints.txt requirements.txt`;
   no `.env*`, key material, `tests`, `docs`, `deploy`, `.git`; no
   credential-like variable in the image environment (`GPG_KEY`, the base
   image's public CPython signing-key fingerprint, is the only exempt name).
5. Disposable PostgreSQL 16 (same digest as the service container) on a
   private network created by this run, no published port, tmpfs data; its
   database name and run label are verified before anything runs against it.
6. API started with `APP_ENV=development`: `/health` → 200 with
   `database: ok`; `/ready` → **503** `schema: not_migrated`; one-off
   `alembic upgrade head` container; `/ready` → **200** `ready`; Docker
   `HEALTHCHECK` → `healthy`; API logs do not contain the database password.
7. Cleanup removes only the containers and network carrying this run's exact
   name and label, on success or failure. The local image tag is kept.

## Database safety

- The suite and the drift check use `ECOHOMELY_TEST_POSTGRES_URL`, which must
  pass the existing fail-closed guard `tests/disposable_db.py` (loopback host,
  explicit port, disposable `ecohomely_test*`/`ecohomely_e2e*` name, no query
  parameters, no redirecting libpq variables, not `DATABASE_URL`). Otherwise
  the drift check exits 2 without connecting.
- The drift check creates `ecohomely_e2e_drift_<12 hex>` (unique per run),
  verifies `current_database()` after connecting, and drops only that exact
  name after re-verifying it. `DATABASE_URL` in CI points at an unreachable
  port and is never used.
- Migrations are executed, never modified. Nothing connects to staging,
  production or a developer database.

## Security

- `permissions: {}` at the top; each job gets `contents: read` only.
- `actions/checkout` with `persist-credentials: false`.
- Actions pinned to full commit SHAs (lightweight tags, verified with
  `git ls-remote` on 2026-11-09): checkout v4.4.0 `11d5960a…`, setup-python
  v5.6.0 `a26af69b…`, upload-artifact v4.6.2 `ea165f8d…`.
- No secrets are read; `pull_request` (not `pull_request_target`).
- Steps run with `bash -eo pipefail` (`defaults.run.shell: bash`).
- Concurrency: superseded pull-request runs are cancelled; `main` runs finish.
- Every job and long step has a timeout.

## Running locally

From the backend root with the project venv active (Python 3.12.4):

```bash
python -m pip check
python scripts/ci/check_constraints.py
python scripts/ci/check_migrations_offline.py --sql-out /tmp/ci-reports/migrations_offline.sql
python scripts/ci/check_config_profiles.py          # never reads .env

# Disposable PostgreSQL 16 (docs/phase1_integration_testing.md)
docker run -d --rm --name ecohomely-ci-test-pg -e POSTGRES_USER=e2e -e POSTGRES_PASSWORD=e2e \
  -e POSTGRES_DB=ecohomely_e2e -p 127.0.0.1:55432:5432 --tmpfs /var/lib/postgresql/data:rw \
  postgres:16@sha256:ca0bd484cb98bf4b24eb1010e73fb3fcbd6714d240fbc1a10eea5b7dbecb641d
export ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e
python scripts/ci/check_migration_drift.py
python -m pytest -q -p no:cacheprovider -rs --junitxml=/tmp/ci-reports/pytest-junit.xml
python scripts/ci/check_pg_coverage.py /tmp/ci-reports/pytest-junit.xml --min-tests 2700
docker stop ecohomely-ci-test-pg

CI_REPORTS_DIR=/tmp/ci-reports bash scripts/ci/docker_smoke.sh   # Docker required
```

Keep report paths outside the repository locally (CI writes `ci-reports/` in
its throwaway workspace).

## Known findings

- **Image Python is 3.12.15**, CI pins 3.12.4. The `python:3.12-slim` digest in
  the `Dockerfile` is unchanged by design; aligning them is an Owner decision.
- No lint/format standard exists in the project (no ruff/flake8/black/mypy
  configuration or dependency), so CI runs none.
- `constraints.txt` has no hashes (`--require-hashes` not adopted).
- The pinned action majors (checkout v4, setup-python v5, upload-artifact v4)
  run on the Node 20 runtime; GitHub's Node 20 deprecation may require newer
  pins. Not verifiable until the workflow runs on GitHub.

## Verified only on GitHub (NOT VERIFIED locally)

Runner image `ubuntu-24.04`; the PostgreSQL service container and its port
binding; `setup-python` downloading 3.12.4 and the pip cache; artifact upload;
job summary; enforcement of `permissions`, `concurrency`, timeouts and
`persist-credentials`; triggers.
