# Phase 1 — integration testing: PostgreSQL, end to end, contracts

Three test layers that prove the apps and the backend work together. None of
them touches a shared or production database.

## 1. A disposable PostgreSQL

Never point these tests at the development database (`ecohomely-postgres`,
port 5432) or any shared one: the PostgreSQL tests **drop and recreate the
schema**. Start a throwaway server instead (in-memory storage, removed on stop):

```bash
docker run -d --rm --name ecohomely-phase1-test-pg \
  -e POSTGRES_USER=e2e -e POSTGRES_PASSWORD=e2e -e POSTGRES_DB=ecohomely_e2e \
  -p 127.0.0.1:55432:5432 --tmpfs /var/lib/postgresql/data:rw postgres:16

export ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e
pytest                                  # PostgreSQL tests now run instead of skipping
docker stop ecohomely-phase1-test-pg    # everything is discarded
```

Without `ECOHOMELY_TEST_POSTGRES_URL`, the PostgreSQL-only tests skip and the
end-to-end and contract tests run on a temporary SQLite file.

### The disposable-database guard (`tests/disposable_db.py`)

Every test and tool that drops or recreates tables goes through one
fail-closed guard. `ECOHOMELY_TEST_POSTGRES_URL` is accepted only when:

- the driver is `postgresql` / `postgresql+psycopg`;
- the **database name** starts with `ecohomely_test` or `ecohomely_e2e`
  (e.g. `ecohomely_e2e`, `ecohomely_test_ci_1`) — `ecohomely`, `postgres`,
  `ecohomely_dev`, `template1` and anything else are refused;
- the host is loopback (`127.0.0.1`, `localhost`, `::1`) with an explicit
  port, one host only, and **no query parameters** (libpq parameters such as
  `host`, `port`, `dbname` or `service` could redirect the connection);
- `PGHOSTADDR`, `PGSERVICE` and `PGSERVICEFILE` are not set;
- it is not the database `DATABASE_URL` points at (environment or `.env`).

Otherwise the test modules fail to collect with `UnsafeTestDatabase` and a
message explaining this setup, before any connection is opened; the
destructive helpers (`_schema`, `record`, the fixtures' teardown) check again
immediately before dropping. SQLite test databases are always allowed. The
guard parses URLs only; its own tests (`tests/test_disposable_db_guard.py`)
never connect to a refused database.

## 2. End to end: `tests/test_e2e_booking_lifecycle.py`

One booking through the real HTTP routes of every party, on one database:
customer session, catalog, booking (and its idempotent replay) → operations
territory, validation, dispatch → worker offer, acceptance, journey, arrival
(radius checked), scope, start, checklist, evidence → customer confirmation →
quality review → `completed`, read back by the customer, the worker and
operations. It also checks isolation (other customer / other worker), refused
duplicates (second dispatch, repeated decision), the released workload, and
the job's complete recorded history — every event, in order, with its
statuses and actor (`EXPECTED_HISTORY`); refused requests record no event.

Today the final step uses the DEVELOPMENT quality route
(`/dev/quality/jobs/{id}/review`): there is no production route to
`completed` yet.

## 3. Cross-repository API contract: `tests/contract/`

- `scenario.py` drives the real routes and records every request body a
  client sends and every response it parses, by name (`customer.*`,
  `worker.*`, `ops.*`, `error.*`).
- `fixtures/*.json` is one recorded run. Besides the lifecycle it covers the
  customer's "Report an issue" decline, a real optional-course training
  assignment (start, progress, complete), the worker availability update, and
  Firebase customer sign-in on the same backend with the fake verifying
  provider: a new account (201), `name_required` (422) and `phone_in_use` (409).
- `test_api_contract_fixtures.py` re-runs the scenario and fails if a
  response no longer has its fixture's **shape** (field names, JSON types,
  nesting), or if a recorded request is no longer what was accepted.

Each client holds a copy of its own fixtures and parses them with its real
repositories and mappers:

| Client | Copy | Test |
|---|---|---|
| Customer App | `test/contract/fixtures/` | `test/contract/api_contract_test.dart` |
| Worker App | `test/contract/fixtures/` | `test/contract/api_contract_test.dart` |
| Management App | `tests/contract/fixtures/` | `tests/contract/api-contract.test.ts` (+ `fixture-types.ts`, checked by `npm run typecheck`) |

When a contract change is intended, regenerate every copy from the backend
and update the clients in the same change:

```bash
python -m tests.contract.export --clients <directory holding instant/ and dashbord/>
ECOHOMELY_CONTRACT_CLIENTS=<same directory> pytest tests/contract   # copies identical
```

Fixtures are generated: never edit them by hand.
