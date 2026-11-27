# M9a: production configuration hardening (backend)

These are code-only changes. No production resource was created and nothing was deployed.

## API documentation is not public in production

- `/docs`, `/redoc` and `/openapi.json` are served in development and test, as before, and
  **never** when `APP_ENV=production`.
- `API_DOCS_ENABLED`:
  - Unset (default): follow the rule above.
  - `false`: hide the docs everywhere.
  - `true` with `APP_ENV=production`: refused at startup.
- In-process `app.openapi()` still works, so the route-inventory tests are unchanged.

## HSTS (optional, off by default)

- `HSTS_MAX_AGE_SECONDS > 0` adds `Strict-Transport-Security: max-age=<n>` to every response,
  error responses included.
- Off by default; the duration is an Owner decision. A suggested rollout is 300 s, then one
  day, then one year.
- No `includeSubDomains` or `preload`: those apply to the whole domain and are a separate
  decision.

## Forwarded headers (Dockerfile)

- Before M9a the image ran `uvicorn --proxy-headers --forwarded-allow-ips "*"`. That trusted
  `X-Forwarded-For` / `-Proto` from any address (staging assessment F5).
- Now it trusts only the addresses in **`FORWARDED_ALLOW_IPS`** (uvicorn reads it; IPs or CIDR
  ranges). The image default is `127.0.0.1,::1`.
- **Each deployment must set its ingress range**, for example the Container Apps environment's
  infrastructure subnet. Until it does, the client address and scheme that the ingress
  forwards are ignored.

## `python -m app.core.config_check`

Validates a deployment's configuration without starting the API, connecting to anything or
writing anything:

```
python -m app.core.config_check              # environment + .env
python -m app.core.config_check --no-env-file  # environment only (containers)
```

- It runs every `Settings` rule and, when M6 enforcement is on, validates the service-area
  file.
- It **refuses** `FORWARDED_ALLOW_IPS=*` in production.
- It **warns** when production has no `FORWARDED_ALLOW_IPS` or HSTS is off.
- It prints a summary with no secrets: no database host, user or password, and no keys.
- Exit code: 0 for OK, 1 for REFUSED. Run it in the release pipeline before every deploy.

## M9b: one Firebase project per deployment environment (strict)

Staging runs with `APP_ENV=production`, so it uses every production safeguard.
`DEPLOYMENT_ENV` says which deployment it is. `config_check` requires exactly:

**F-1 correction (R1 identity build step 2, 17 Nov 2026).** The project ids are now the ones
recorded in M0 (handover §13 F-1). No staging project is assigned (handover §21 item 25), so
staging is refused until one is recorded in `app/core/config_check.py`. The former names
`ecohomely-dev`, `ecohomely-staging` and `ecohomely-prod` are no longer recognised.

| `APP_ENV` | `DEPLOYMENT_ENV` | `FIREBASE_PROJECT_ID` and `WORKER_FIREBASE_PROJECT_ID` |
| --- | --- | --- |
| `development` / `test` | unset or `development` | `ecohomely-dev-4e198`, when Firebase sign-in is used or a project is set |
| `production` | `staging` | none assigned: **refused** |
| `production` | `production` | `ecohomely-app` |

`Settings` itself (so API startup too) refuses `ecohomely-app` unless `APP_ENV=production`: a
development or test API never verifies production sign-ins (R1 identity R-5).

Anything else is **refused** (exit code 1):
- `ecohomely-dev-4e198` with `APP_ENV=production`;
- `APP_ENV=production` without `DEPLOYMENT_ENV`, or with `development`;
- `staging` / `production` without `APP_ENV=production`;
- an unknown value, such as `prod` or `Production`;
- any other project ID. Values are exact; only surrounding spaces are ignored.

Other notes:
- `DEPLOYMENT_ENV` is read **only** by `config_check`. API startup is unchanged, and so is
  every M1–M9a rule.
- It is a deployment check, like `FORWARDED_ALLOW_IPS`. Run it before every deploy.
- UAT is a staging deployment (customer app `docs/uat_readiness.md`). No staging Firebase project
  is assigned yet, so a staging deployment is refused.
- `WORKER_FIREBASE_PROJECT_ID` is checked too (F-1): customers and partners share the Firebase
  project (R1 identity design §4.3).
- Tests: `tests/test_m9b_firebase_project.py`, which covers every `APP_ENV` × `DEPLOYMENT_ENV` ×
  project combination plus the specific refusals.

## Tests

`tests/test_m9a_production_hardening.py` covers the docs per environment, the HSTS header and
its limits, `config_check` (valid, refused, never prints secrets, service-area file, exit
codes), and the Dockerfile's proxy trust.
