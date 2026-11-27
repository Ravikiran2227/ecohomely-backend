"""M9c.3.2: run `python -m app.core.config_check` against CI profiles.

    python scripts/ci/check_config_profiles.py

Each profile is a complete, NON-SECRET set of environment variables (test
identifiers only: reserved `.invalid` hosts, a placeholder tenant GUID, no
keys, passwords or real accounts; the Firebase project ids are public
identifiers). config_check is run in a child process with ONLY that
environment (plus what Python needs to start) and with `--no-env-file`, so
neither the runner's environment nor a developer's `.env` can leak in.
config_check itself never connects to anything.

R1 identity build step 2 (F-1, 17 Nov 2026): the project ids are the ones
recorded in M0 (production `ecohomely-app`, development
`ecohomely-dev-4e198`); no staging project is assigned yet, so the
production-shaped positive profile is now `production`, and `staging` must
be REFUSED until the owner assigns its project (handover §21 item 25).

- development: the defaults a local developer runs with -> must be OK.
- production: production-shaped (APP_ENV=production, DEPLOYMENT_ENV=production,
  Firebase project ecohomely-app for customers and workers, explicit sign-in
  kinds, revocation check on, Entra staff auth, GCS evidence with an IAM
  signer (Stage 4; Azure Blob is refused in production), TLS database URL,
  ingress range) -> must be OK.
- production with FORWARDED_ALLOW_IPS=* -> must be REFUSED (guards the check).
- production with the development Firebase project (customer or worker) -> REFUSED.
- production without FIREBASE_ACCEPTED_SIGNIN_KINDS, without
  WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS (worker auth firebase, R1-FU1), with
  an unknown worker sign-in kind, or with the revocation check off -> REFUSED.
- staging (no project assigned) -> REFUSED.
- development with the production Firebase project -> REFUSED.

Exit 0 when every profile gives its expected result, 1 otherwise.
"""

import os
import subprocess
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]

DEVELOPMENT = {
    "APP_ENV": "development",
    "DATABASE_URL": "postgresql+psycopg://ci:ci-placeholder@127.0.0.1:1/ecohomely_ci_unused",
}

PRODUCTION = {
    "APP_ENV": "production",
    "DEPLOYMENT_ENV": "production",
    "DATABASE_URL": "postgresql+psycopg://ci:ci-placeholder@db.example.invalid:5432/ecohomely?sslmode=require",
    "CUSTOMER_AUTH_PROVIDER": "firebase",
    "FIREBASE_PROJECT_ID": "ecohomely-app",
    "WORKER_AUTH_PROVIDER": "firebase",
    "WORKER_FIREBASE_PROJECT_ID": "ecohomely-app",
    "FIREBASE_ACCEPTED_SIGNIN_KINDS": "phone,custom",
    "WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS": "phone",
    "FIREBASE_CHECK_REVOKED": "true",
    "STAFF_AUTH_PROVIDER": "entra",
    "ENTRA_TENANT_ID": "00000000-0000-0000-0000-000000000000",
    "ENTRA_API_AUDIENCE": "00000000-0000-0000-0000-000000000001",
    "ENTRA_REQUIRED_SCOPE": "access_as_user",
    "EVIDENCE_STORAGE_PROVIDER": "gcs",  # Stage 4 (owner decision 20 Nov 2026): GCS only in production
    "EVIDENCE_GCS_BUCKET": "ecohomely-ci-evidence",
    "EVIDENCE_GCS_SIGNER_EMAIL": "ecohomely-api@ecohomely-ci.iam.gserviceaccount.com",
    "EVIDENCE_STORAGE_REQUIRED": "true",
    "FORWARDED_ALLOW_IPS": "10.0.0.0/16",
    "HSTS_MAX_AGE_SECONDS": "300",
}


def _without(profile: dict[str, str], name: str) -> dict[str, str]:
    return {k: v for k, v in profile.items() if k != name}


PROFILES = [
    ("development", DEVELOPMENT, True),
    ("production", PRODUCTION, True),
    ("production, FORWARDED_ALLOW_IPS=*", {**PRODUCTION, "FORWARDED_ALLOW_IPS": "*"}, False),
    ("production, development Firebase project",
     {**PRODUCTION, "FIREBASE_PROJECT_ID": "ecohomely-dev-4e198"}, False),
    ("production, development worker Firebase project",
     {**PRODUCTION, "WORKER_FIREBASE_PROJECT_ID": "ecohomely-dev-4e198"}, False),
    ("production, former project name ecohomely-prod",
     {**PRODUCTION, "FIREBASE_PROJECT_ID": "ecohomely-prod", "WORKER_FIREBASE_PROJECT_ID": "ecohomely-prod"}, False),
    ("production, sign-in kinds not stated", _without(PRODUCTION, "FIREBASE_ACCEPTED_SIGNIN_KINDS"), False),
    ("production, worker sign-in kinds not stated",
     _without(PRODUCTION, "WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS"), False),
    ("production, unknown worker sign-in kind",
     {**PRODUCTION, "WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS": "phone,password"}, False),
    ("production, revocation check off", {**PRODUCTION, "FIREBASE_CHECK_REVOKED": "false"}, False),
    ("staging (no Firebase project assigned)", {**PRODUCTION, "DEPLOYMENT_ENV": "staging"}, False),
    ("development, production Firebase project",
     {**DEVELOPMENT, "CUSTOMER_AUTH_PROVIDER": "firebase", "FIREBASE_PROJECT_ID": "ecohomely-app"}, False),
    # Stage 4 (owner decision 20 Nov 2026): production evidence storage is GCS only.
    ("production, Azure Blob evidence (refused, GCS only)",
     {**_without(_without(PRODUCTION, "EVIDENCE_GCS_BUCKET"), "EVIDENCE_GCS_SIGNER_EMAIL"),
      "EVIDENCE_STORAGE_PROVIDER": "azure_blob", "EVIDENCE_AZURE_ACCOUNT_URL": "https://ecohomelyci.blob.core.windows.net",
      "EVIDENCE_AZURE_CREDENTIAL": "managed_identity"}, False),
    ("production, GCS without the IAM signer", _without(PRODUCTION, "EVIDENCE_GCS_SIGNER_EMAIL"), False),
]

# What a Python child process needs to start on Linux and Windows; nothing
# application-related is inherited.
PASSTHROUGH = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG", "LC_ALL")


def run(profile: dict[str, str]) -> tuple[int, str]:
    env = {k: os.environ[k] for k in PASSTHROUGH if k in os.environ}
    env.update(profile)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run([sys.executable, "-m", "app.core.config_check", "--no-env-file"],
                            cwd=BACKEND_ROOT, env=env, capture_output=True, text=True, timeout=120)
    return result.returncode, result.stdout + result.stderr


def main() -> int:
    failures = 0
    secrets = [v for profile in (DEVELOPMENT, PRODUCTION) for k, v in profile.items() if k == "DATABASE_URL"]
    for name, profile, expect_ok in PROFILES:
        code, output = run(profile)
        ok = code == 0
        verdict = "as expected" if ok == expect_ok else "UNEXPECTED"
        print(f"--- profile: {name} (expect {'OK' if expect_ok else 'REFUSED'}) -> exit {code}, {verdict}")
        print(output.rstrip())
        # config_check promises never to echo the database URL / credentials.
        leaked = [s for s in secrets if s in output] + (["ci-placeholder"] if "ci-placeholder" in output else [])
        if leaked:
            print("ERROR: config_check output contains the database URL or password")
            failures += 1
        if ok != expect_ok:
            failures += 1
    print("RESULT: OK" if not failures else f"RESULT: {failures} PROFILE FAILURES")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
