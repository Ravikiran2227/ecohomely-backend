"""M9a: validate a deployment's configuration WITHOUT starting the API.

    python -m app.core.config_check [--env-file PATH | --no-env-file]

Loads `Settings` exactly as the API would (environment variables, plus
`.env` unless told otherwise) and runs every startup rule that needs no
network or database: all `Settings` validators, the M6 service-area file
when enforcement is on, and the deployment rules below. Prints a summary
with NO secret values (no database host, user or password, no keys) and
exits 0 when the configuration would start, 1 otherwise.

Deployment rules checked here (they live outside `Settings`):
- `FORWARDED_ALLOW_IPS` (read by uvicorn, see the Dockerfile) must not be
  `*` in production: forwarded client address and scheme are trusted only
  from the platform's ingress.
- M9b, corrected by F-1 (R1 identity build step 2, 17 Nov 2026; the
  project ids recorded in M0, handover §13 F-1): `DEPLOYMENT_ENV`,
  `FIREBASE_PROJECT_ID` (customer sign-in) and `WORKER_FIREBASE_PROJECT_ID`
  (worker sign-in, when set) must match exactly:
  - `development` (APP_ENV=development or test; DEPLOYMENT_ENV unset or
    `development`) uses `ecohomely-dev-4e198` when Firebase is configured;
  - `staging` (APP_ENV=production): NO staging Firebase project is assigned
    yet (owner decision, handover §21 item 25), so a staging deployment is
    REFUSED until one is recorded here;
  - `production` (APP_ENV=production) uses `ecohomely-app`.
  With APP_ENV=production, DEPLOYMENT_ENV must say `staging` or
  `production`. The development project is never accepted with
  APP_ENV=production, and `Settings` itself refuses the production project
  outside APP_ENV=production. The former names `ecohomely-dev`,
  `ecohomely-staging` and `ecohomely-prod` are not recognised.
- T2-M3: staff sign-in (`_staff_auth_errors`): the local staff sign-in only for the development deployment on a
  loopback API host and database (finding F5); Firebase staff sign-in only with the deployment's project, TOTP
  required, and in production explicitly enabled, revocation checks on, no test-only fallback, Entra kept.
- REVIEW_S1 H11: the test clock (`TEST_CLOCK_ENABLED`) only for the development deployment on a loopback API host and
  database (`_test_clock_errors`).

Warnings (reported, never fatal): HSTS off in production, and production
without a configured `FORWARDED_ALLOW_IPS` (the image default trusts only
loopback, so the client address and scheme from the ingress are ignored).

Nothing is connected to and nothing is written."""

import argparse
import os
import sys
from dataclasses import dataclass, field

from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.core.config import PRODUCTION_FIREBASE_PROJECT_ID, Settings, is_razorpay_live_key_id


# M9b / F-1: the development Firebase project (M0 record), never used with APP_ENV=production.
DEV_FIREBASE_PROJECT_ID = "ecohomely-dev-4e198"
# M9b / F-1: the one Firebase project (customer and worker sign-in) of each
# deployment environment. `None`: no project is assigned (refused).
FIREBASE_PROJECTS: dict[str, str | None] = {
    "development": DEV_FIREBASE_PROJECT_ID,
    "staging": None,
    "production": PRODUCTION_FIREBASE_PROJECT_ID,
}
STAGING_UNASSIGNED = ("no staging Firebase project is assigned yet (owner decision, handover section 21 item 25): "
                      "DEPLOYMENT_ENV=staging is refused until one is recorded")


def _deployment(settings: Settings) -> tuple[str | None, list[str]]:
    """The deployment environment (development / staging / production) and
    the errors that make it unknown. Exact values only."""
    raw = settings.deployment_env
    value = None if raw is None or not raw.strip() else raw.strip()
    if value is not None and value not in FIREBASE_PROJECTS:
        return None, ["DEPLOYMENT_ENV must be development, staging or production"]
    if settings.app_env == "production":
        if value is None:
            return None, ["DEPLOYMENT_ENV must be set to staging or production when APP_ENV=production "
                          "(it selects the Firebase project)"]
        if value == "development":
            return None, ["DEPLOYMENT_ENV=development cannot run with APP_ENV=production"]
        return value, []
    if value is not None and value != "development":
        return None, [f"DEPLOYMENT_ENV={value} needs APP_ENV=production"]
    return "development", []


def _firebase_project_errors(settings: Settings, deployment: str) -> list[str]:
    """FIREBASE_PROJECT_ID (and WORKER_FIREBASE_PROJECT_ID, when set or when
    worker sign-in is Firebase) must be exactly the deployment's project.
    Development without Firebase (dev sign-in, no project) is allowed."""
    expected = FIREBASE_PROJECTS[deployment]
    if expected is None:
        return [STAGING_UNASSIGNED]
    errors = []
    for name, value, provider in (
            ("FIREBASE_PROJECT_ID", settings.firebase_project_id, settings.customer_auth_provider),
            ("WORKER_FIREBASE_PROJECT_ID", settings.worker_firebase_project_id, settings.worker_auth_provider)):
        project = (value or "").strip()
        if not project and (provider != "firebase"
                            and (deployment == "development" or name == "WORKER_FIREBASE_PROJECT_ID")):
            continue
        if project == expected:
            continue
        if settings.app_env == "production" and project == DEV_FIREBASE_PROJECT_ID:
            errors.append(f"{name} must not be the development project {DEV_FIREBASE_PROJECT_ID} "
                          f"when APP_ENV=production: the {deployment} deployment uses {expected}")
        else:
            errors.append(f"{name} must be {expected} for DEPLOYMENT_ENV={deployment}")
    return errors


LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def _database_is_loopback(url: str) -> bool:
    try:
        parsed = make_url(url)
    except Exception:  # noqa: BLE001 - never echo the URL
        return False
    return parsed.get_backend_name() == "sqlite" or (parsed.host or "").lower().strip("[]") in LOOPBACK_HOSTS


def _storage_errors(settings: Settings, production: bool, environ: dict[str, str] | None = None) -> list[str]:
    """Stage 4 (owner decision 20 Nov 2026, OD-P3-1/2): production evidence and KYC storage is Google Cloud Storage only;
    Azure Blob and the local stores are refused, and a GCS store never runs on a service-account key file."""
    environ = dict(os.environ) if environ is None else environ
    errors: list[str] = []
    if production and settings.evidence_storage_provider != "gcs":
        errors.append(f"EVIDENCE_STORAGE_PROVIDER={settings.evidence_storage_provider} is refused when "
                      "APP_ENV=production: only gcs (Google Cloud Storage) is allowed")
    if production and settings.kyc_storage_provider not in ("none", "gcs"):
        errors.append(f"KYC_STORAGE_PROVIDER={settings.kyc_storage_provider} is refused when APP_ENV=production: "
                      "only gcs (Google Cloud Storage) is allowed")
    gcs = "gcs" in (settings.evidence_storage_provider, settings.kyc_storage_provider)
    if gcs and environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        errors.append("GOOGLE_APPLICATION_CREDENTIALS is set: GCS storage must use the runtime service account, "
                      "never a service-account key file")
    return errors


def _test_clock_errors(settings: Settings, deployment: str | None) -> list[str]:
    """REVIEW_S1 H11: the movable TEST CLOCK (`/dev/test-clock`; moving it fires the money deadlines) runs only for the
    development deployment, on a loopback API host and against a loopback database, as the local staff sign-in. Checked
    here as well as in `Settings` (fail closed even if a validator changes). `deployment` None (invalid) is refused."""
    if not settings.test_clock_enabled:
        return []
    errors = []
    if deployment != "development" or settings.app_env not in ("development", "test"):
        errors.append("TEST_CLOCK_ENABLED is allowed only for DEPLOYMENT_ENV=development (APP_ENV development or test)")
    if settings.api_host.strip().lower() not in LOOPBACK_HOSTS:
        errors.append("TEST_CLOCK_ENABLED needs API_HOST on a loopback address")
    if not _database_is_loopback(settings.database_url):
        errors.append("TEST_CLOCK_ENABLED needs a loopback database (moving the clock runs refunds and payouts)")
    return errors


BILLING_PRICE_FIELDS = ("subscription_price_solo_minor", "subscription_price_team_minor")


def _billing_errors(settings: Settings, deployment: str | None) -> list[str]:
    """S1-T3: the subscription prices in the code are PROVISIONAL test values (owner input). Outside development, billing
    runs only when BOTH prices were set explicitly in the environment (never the built-in default)."""
    if not settings.subscription_billing_enabled or deployment == "development":
        return []
    missing = [name.upper() for name in BILLING_PRICE_FIELDS if name not in settings.model_fields_set]
    return [f"SUBSCRIPTION_BILLING_ENABLED needs {name} set explicitly (the default is a test value)"
            for name in missing]


TOLET_PRICE_FIELDS = ("tolet_weekly_price_minor", "tolet_monthly_price_minor")


def _tolet_errors(settings: Settings, deployment: str | None) -> list[str]:
    """S1-T4: the ToLet plan prices in the code are the existing live values, still PROVISIONAL (owner input, P-53).
    Outside development, ToLet payments run only when both prices were set explicitly."""
    if not settings.tolet_enabled or deployment == "development":
        return []
    return [f"TOLET_ENABLED needs {name.upper()} set explicitly (the default is a test value)"
            for name in TOLET_PRICE_FIELDS if name not in settings.model_fields_set]


def _staff_auth_errors(settings: Settings, deployment: str | None) -> list[str]:
    """T2-M3: staff sign-in rules checked here as well as in `Settings` (fail closed even if a validator changes).

    - F5 (reviewing session, handover 10F): the local staff sign-in (no second factor) runs only for the development
      deployment, on a loopback API host AND against a loopback database (it is seeded with super-admin grants).
      `deployment` is None when DEPLOYMENT_ENV is invalid: refused as well.
    - Firebase staff sign-in (handover 10G): the project of the deployment (production: the production project,
      development: the development project or a local `demo-*` emulator project); TOTP always required; in
      production explicitly enabled, revocation checks on, no test-only TOTP fallback, Entra configured for Instant
      Ops."""
    errors: list[str] = []
    if settings.staff_auth_provider == "local":
        if deployment != "development":
            errors.append("STAFF_AUTH_PROVIDER=local is allowed only for DEPLOYMENT_ENV=development")
        if settings.api_host.strip().lower() not in LOOPBACK_HOSTS:
            errors.append("STAFF_AUTH_PROVIDER=local needs API_HOST on a loopback address")
        if not _database_is_loopback(settings.database_url):
            errors.append("STAFF_AUTH_PROVIDER=local needs a loopback database (the local profile is seeded with "
                          "super-admin grants)")
    if settings.staff_auth_provider != "firebase":
        return errors
    from app.auth.firebase_staff import FirebaseAndEntraStaffVerifier, FirebaseStaffVerifier

    if not (FirebaseStaffVerifier.requires_second_factor and FirebaseAndEntraStaffVerifier.requires_second_factor):
        errors.append("Firebase staff sign-in must require the TOTP second factor")
    if settings.staff_password_only_enabled and deployment not in (None, "development"):
        errors.append("STAFF_PASSWORD_ONLY_ENABLED is allowed only for DEPLOYMENT_ENV=development")
    if settings.staff_single_admin_enabled and deployment not in (None, "development"):
        errors.append("STAFF_SINGLE_ADMIN_ENABLED is allowed only for DEPLOYMENT_ENV=development")
    project = (settings.staff_firebase_project_id or "").strip()
    if deployment == "development":
        if project != DEV_FIREBASE_PROJECT_ID and not project.startswith("demo-"):
            errors.append(f"STAFF_FIREBASE_PROJECT_ID must be {DEV_FIREBASE_PROJECT_ID} or a demo-* emulator "
                          "project for DEPLOYMENT_ENV=development")
    elif deployment is not None:
        expected = FIREBASE_PROJECTS[deployment]
        if expected is None:
            errors.append(f"Firebase staff sign-in: {STAGING_UNASSIGNED}")
        elif project != expected:
            errors.append(f"STAFF_FIREBASE_PROJECT_ID must be {expected} for DEPLOYMENT_ENV={deployment}")
    if settings.app_env == "production" or deployment in ("staging", "production"):
        if not settings.staff_firebase_production_enabled:
            errors.append("STAFF_FIREBASE_PRODUCTION_ENABLED must be true for Firebase staff sign-in in production")
        if not settings.staff_firebase_check_revoked:
            errors.append("STAFF_FIREBASE_CHECK_REVOKED must be true for Firebase staff sign-in in production")
        if settings.staff_totp_fallback_enabled:
            errors.append("STAFF_TOTP_FALLBACK_ENABLED (test-only) must be false in production")
        if not all((v or "").strip() for v in (settings.entra_tenant_id, settings.entra_api_audience,
                                               settings.entra_required_scope)):
            errors.append("Microsoft Entra must stay configured for Instant Ops beside Firebase staff sign-in")
    return errors


@dataclass
class Report:
    ok: bool
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def render(self) -> str:
        out = ["ECOHOMELY configuration check", *[f"  {line}" for line in self.lines]]
        out += [f"WARNING: {w}" for w in self.warnings]
        out += [f"ERROR: {e}" for e in self.errors]
        out.append("RESULT: OK" if self.ok else "RESULT: REFUSED")
        return "\n".join(out)


def _validation_messages(error: ValidationError) -> list[str]:
    # `hide_input_in_errors` keeps the input (e.g. DATABASE_URL) out of these.
    return [f"{'.'.join(str(p) for p in e['loc']) or 'settings'}: {e['msg']}" for e in error.errors()]


def _database_summary(url: str) -> str:
    try:
        parsed = make_url(url)
    except Exception:  # noqa: BLE001 - never echo the URL
        return "unparseable"
    tls = parsed.query.get("sslmode", "not set")
    local = (parsed.host or "").lower() in ("localhost", "127.0.0.1", "::1")
    return f"{parsed.get_backend_name()}, {'loopback' if local else 'remote'}, sslmode={tls}"


def check(environ: dict[str, str] | None = None, env_file: str | None = ".env") -> Report:
    """The checks, testable: [environ] holds the deployment variables read
    outside `Settings` (default: the process environment)."""
    environ = dict(os.environ) if environ is None else environ
    try:
        settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    except ValidationError as error:
        return Report(ok=False, errors=_validation_messages(error))

    report = Report(ok=True)
    production = settings.app_env == "production"
    forwarded = environ.get("FORWARDED_ALLOW_IPS")
    deployment, deployment_errors = _deployment(settings)
    report.lines += [
        f"APP_ENV: {settings.app_env}",
        f"deployment environment: {deployment or 'UNKNOWN'}"
        + (f" (Firebase project must be {FIREBASE_PROJECTS[deployment] or 'UNASSIGNED'})" if deployment else ""),
        f"database: {_database_summary(settings.database_url)}",
        f"customer auth: {settings.customer_auth_provider}"
        + (f" (project {settings.firebase_project_id})" if settings.firebase_project_id else ""),
        f"worker auth: {settings.worker_auth_provider}"
        + (f" (project {settings.worker_firebase_project_id})" if settings.worker_firebase_project_id else ""),
        f"Firebase sign-in kinds: customer {', '.join(settings.accepted_signin_kinds)};"
        f" worker {', '.join(settings.worker_accepted_signin_kinds)}"
        f" (revocation check on sensitive routes: {'on' if settings.firebase_check_revoked else 'off'})",
        f"staff auth: {settings.staff_auth_provider}" + (
            f" (project {settings.staff_firebase_project_id}; second factor TOTP: required; revocation check: "
            f"{'on' if settings.staff_firebase_check_revoked else 'off'}; test-only TOTP fallback: "
            f"{'ON' if settings.staff_totp_fallback_enabled else 'off'}; Entra for Instant Ops: "
            f"{'on' if (settings.entra_tenant_id or '').strip() else 'off'})"
            if settings.staff_auth_provider == "firebase" else ""),
        f"staff department scoping: {settings.staff_department_scoping}",
        f"dev auth routes: {'on' if settings.dev_auth_active else 'off'}",
        f"test clock (/dev/test-clock): {'ON' if settings.test_clock_enabled else 'off'}",
        f"evidence storage: {settings.evidence_storage_provider}"
        f" (required: {str(settings.evidence_storage_required).lower()})"
        + (f", bucket {settings.evidence_gcs_bucket}" if settings.evidence_storage_provider == "gcs" else ""),
        f"KYC storage: {settings.kyc_storage_provider}"
        + (f", bucket {settings.kyc_gcs_bucket}" if settings.kyc_storage_provider == "gcs" else ""),
        f"CORS origins: {', '.join(settings.cors_origins) or 'none'}",
        f"API docs (/docs, /redoc, /openapi.json): {'served' if settings.api_docs_served else 'off'}",
        f"HSTS: {f'max-age={settings.hsts_max_age_seconds}' if settings.hsts_max_age_seconds else 'off'}",
        f"FORWARDED_ALLOW_IPS: {forwarded if forwarded is not None else 'not set (uvicorn default: loopback)'}",
        f"service-area enforcement: {'ON' if settings.service_area_enforcement_enabled else 'off'}",
        f"bathroom cleaning (customer): {'ON' if settings.bathroom_cleaning_customer_enabled else 'off'}",
        f"re-clean workflow: {'ON' if settings.re_clean_workflow_enabled else 'off'}",
    ]

    if settings.service_area_enforcement_enabled:
        from app.service_area.config import ServiceAreaConfigError, load_service_area

        try:
            load_service_area(settings.service_area_config_path, production=settings.app_env == "production")
        except ServiceAreaConfigError as exc:
            report.errors.append(f"SERVICE_AREA_ENFORCEMENT_ENABLED: invalid service-area configuration: {exc}")

    if production:
        trusted = [h.strip() for h in (forwarded or "").split(",") if h.strip()]
        if "*" in trusted:
            report.errors.append("FORWARDED_ALLOW_IPS must not be '*' when APP_ENV=production: trust only "
                                 "the platform ingress addresses or ranges")
        if forwarded is None:
            # F2 (handover 10F): the public rate limit keys on the client address; without the ingress range every user
            # behind the ingress shares one address (one user's requests would limit everybody).
            report.errors.append("FORWARDED_ALLOW_IPS must be set when APP_ENV=production: the client address "
                                 "(used by the public rate limit) and scheme forwarded by the ingress are otherwise "
                                 "ignored; name the ingress addresses or ranges")
        if not settings.hsts_max_age_seconds:
            report.warnings.append("HSTS is off (HSTS_MAX_AGE_SECONDS=0): an Owner decision is pending")

    # F-2: live-mode Razorpay keys belong to the production deployment only.
    # `Settings` refuses them when APP_ENV is not production; staging runs
    # with APP_ENV=production, so it is refused here.
    if (is_razorpay_live_key_id(settings.razorpay_key_id) or settings.razorpay_mode == "live") \
            and deployment != "production":
        report.errors.append("RAZORPAY_KEY_ID/RAZORPAY_MODE is live-mode: live-mode Razorpay keys are allowed only for "
                             "DEPLOYMENT_ENV=production (use a rzp_test_ key in "
                             f"{deployment or 'an unknown deployment'})")

    report.errors += _storage_errors(settings, production)  # Stage 4 (owner decision 20 Nov 2026): GCS only
    report.errors += _staff_auth_errors(settings, deployment)
    report.errors += _test_clock_errors(settings, deployment)
    report.errors += _billing_errors(settings, deployment)  # S1-T3
    report.errors += _tolet_errors(settings, deployment)  # S1-T4
    report.errors += deployment_errors
    if deployment is not None:
        report.errors += _firebase_project_errors(settings, deployment)

    report.ok = not report.errors
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.core.config_check", description=__doc__.split("\n")[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--env-file", default=".env", help="dotenv file to read as well (default: .env)")
    group.add_argument("--no-env-file", action="store_true", help="read the process environment only")
    args = parser.parse_args(argv)
    report = check(env_file=None if args.no_env_file else args.env_file)
    print(report.render())
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
