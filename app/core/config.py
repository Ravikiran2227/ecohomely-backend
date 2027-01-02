"""Environment-based configuration. Values come from env vars or `.env`."""

import re
from functools import lru_cache
from urllib.parse import urlsplit
from typing import Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LogFormat = Literal["text", "json"]
CustomerAuthProvider = Literal["dev", "firebase"]
WorkerAuthProvider = Literal["dev", "firebase"]
StaffAuthProvider = Literal["none", "entra", "local", "firebase"]  # `local`: T-M1b, dev/test on loopback only; `firebase`: T2-M2
LOOPBACK_API_HOSTS = ("127.0.0.1", "localhost", "::1")
EvidenceStorageProvider = Literal["none", "azure_blob", "local_dev", "gcs"]  # S1-T1: local_dev never in production
# Stage 4 (owner decision 20 Nov 2026, OD-P3-1/2): production evidence storage is `gcs` only (Azure stays as code).
AzureStorageCredential = Literal["managed_identity", "azure_cli"]
PaymentProviderName = Literal["mock", "razorpay", "cashfree"]
AZURE_CONTAINER_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])")
# R1 identity: the Firebase sign-in kinds a Firebase provider can accept.
FIREBASE_SIGNIN_KINDS = ("phone", "custom")
# F-1 (handover §13; M0 records): the PRODUCTION Firebase project. Refused
# outside APP_ENV=production (`_r1_identity_fails_closed`); `config_check`
# requires it for DEPLOYMENT_ENV=production.
PRODUCTION_FIREBASE_PROJECT_ID = "ecohomely-app"

# F-2: Razorpay key ids carry their mode as a prefix (`rzp_test_` / `rzp_live_`).
RAZORPAY_LIVE_KEY_PREFIX = "rzp_live_"


def is_razorpay_live_key_id(key_id: str | None) -> bool:
    """True for a live-mode Razorpay key id (case-insensitive, surrounding
    whitespace ignored). Looks at the public key id only; never at a secret."""
    return (key_id or "").strip().lower().startswith(RAZORPAY_LIVE_KEY_PREFIX)


class Settings(BaseSettings):
    # Phase 2.7: validation errors never echo the input (DATABASE_URL carries
    # the database password; errors end up in startup logs).
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    app_env: Literal["development", "test", "production"] = "development"
    # Required: no default, so a missing DATABASE_URL fails at startup.
    database_url: str
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    log_level: LogLevel = "INFO"
    # Instant Cycle 6 WS3: `text` (default, unchanged) or `json` (one object per line, for Log Analytics).
    log_format: LogFormat = "text"
    # Browser origins allowed to call the API cross-origin (e.g. the deployed
    # Management App), comma-separated, exact `scheme://host[:port]`. Empty
    # (default): no CORS headers at all — same-origin / reverse-proxy only.
    # Bearer tokens only: credentials (cookies) are never allowed.
    cors_allowed_origins: str = ""
    enable_dev_auth: bool = False
    # Module 55E-1: the customer API's identity provider. `dev` is the
    # unsigned Module 54 `dev-customer-account:` principal (development/test
    # only); `firebase` verifies Firebase ID tokens for FIREBASE_PROJECT_ID.
    customer_auth_provider: CustomerAuthProvider = "dev"
    firebase_project_id: str | None = None
    # Read only to refuse it in production: the Firebase Admin SDK accepts
    # UNSIGNED tokens while FIREBASE_AUTH_EMULATOR_HOST is set.
    firebase_auth_emulator_host: str | None = None
    # Phase 2: the Worker API's identity. `dev` is the unsigned
    # `dev:<worker_id>:<workforce_type>` token, and only while dev auth is
    # active (never in production); `firebase` verifies Firebase Phone ID
    # tokens for WORKER_FIREBASE_PROJECT_ID and maps the UID to the worker
    # Operations linked to it explicitly (`workers.auth_subject`).
    worker_auth_provider: WorkerAuthProvider = "dev"
    worker_firebase_project_id: str | None = None
    # R1 identity (00_PROJECT_DOCUMENTATION/R1_IDENTITY_DESIGN.md §7): the
    # Firebase sign-in kinds the CUSTOMER API accepts, comma-separated:
    # `phone` (Firebase Phone OTP; the default) and/or `custom` (a session
    # from a custom token minted by the ECOHOMELY login functions, with the
    # `eh_*` claims; the customer provider accepts only `eh_role=customer`).
    # Production must state it explicitly.
    firebase_accepted_signin_kinds: str = "phone"
    # R1-FU1: the same, separately, for the WORKER API (the worker provider
    # accepts only `eh_role=partner`). Default `phone`; production with
    # WORKER_AUTH_PROVIDER=firebase must state it explicitly.
    worker_firebase_accepted_signin_kinds: str = "phone"
    # R1 identity (O-5): sensitive routes (payments, payouts, profile / bank
    # changes) check Firebase session revocation. Needs Application Default
    # Credentials with Firebase Authentication read access (one Firebase call
    # per sensitive request). Off: those routes verify without the check
    # (development / test only). Production must set it true.
    firebase_check_revoked: bool = False
    # Phase 2: Operations / Quality staff identity. `none`: no production
    # staff routes (dev staff tokens exist only with dev auth); `entra`:
    # Microsoft Entra ID v2.0 access tokens for this API, verified against
    # the tenant's published signing keys, mapped to `staff_members` and
    # explicit role grants. All three values are public identifiers.
    staff_auth_provider: StaffAuthProvider = "none"
    entra_tenant_id: str | None = None
    # Compared exactly with the token's `aud`. For the v2.0 access tokens
    # this API requires, Entra sets `aud` to the API registration's
    # Application (client) id (a GUID), not its Application ID URI
    # (`api://...`); the URI only appears in the scope the client requests.
    entra_api_audience: str | None = None
    # The bare delegated scope name staff tokens must carry as one of the
    # space-separated values in `scp` (e.g. "access_as_user"), matched
    # exactly. Not the full "<Application ID URI>/<scope>" string the
    # Management App requests. App-only tokens carry no `scp`.
    entra_required_scope: str | None = None
    # T2-M2: `STAFF_AUTH_PROVIDER=firebase`: Firebase ID tokens of this project with `eh_role=staff` and a TOTP second
    # factor (contract section 2; the factor is always required, no setting turns it off). The TOTP fallback is the
    # TEST-ONLY fixed-seed verifier of contract D8: only with the local Auth emulator and a `demo-*` project.
    staff_firebase_project_id: str | None = None
    staff_totp_fallback_enabled: bool = False
    # UAT ONLY (owner, 22 Dec 2026): staff sign in with e-mail and password, no second factor. Off by default; accepted
    # only outside production and only with the development Firebase project.
    staff_password_only_enabled: bool = False
    # UAT ONLY (owner, 31 Dec 2026): ONE Super Admin adds staff and changes access alone, applied at once. Off by
    # default (two different Super Admins); accepted only outside production with the development Firebase project.
    staff_single_admin_enabled: bool = False
    # Console "Add staff member": a service account key (JSON) of the staff Firebase project with the Firebase
    # Authentication Admin role. A secret: set it only in the hosting environment. Unset = the route answers 503.
    staff_admin_firebase_key: SecretStr | None = None
    # Gate 1 list: staff see the Regular partners (name, masked phone), read only, from the Firestore of
    # WORKER_FIREBASE_PROJECT_ID with STAFF_ADMIN_FIREBASE_KEY (same project only). Off by default.
    regular_partner_directory_enabled: bool = False
    # T2-M3 (handover 10G): production accepts Firebase staff sign-in only when explicitly enabled, with revocation
    # checks on (credentials with Firebase Authentication read access, used lazily), the production project, and
    # Microsoft Entra configured as well (Entra stays accepted for Instant Ops until S2).
    staff_firebase_production_enabled: bool = False
    staff_firebase_check_revoked: bool = False
    # IAM-STF-007 (one staff login, S2; T2-90): with Firebase staff sign-in, Microsoft Entra stays accepted for Instant
    # Ops only while this is true (default: unchanged). The developer switches Entra off with STAFF_ENTRA_ENABLED=false;
    # then only the Firebase staff realm (TOTP) signs staff in, Instant Ops included, and Entra tokens are refused.
    staff_entra_enabled: bool = True
    # T2-M2: department scoping of staff grants. `enforced` (P4: a role needs its department; DH only for the
    # departments they head) or `interim` (decision T-4: loopback MVP runs only). Unset: `interim` for development/test
    # on a loopback API_HOST, otherwise `enforced`. Production and non-loopback hosts refuse `interim`.
    staff_department_scoping: Literal["interim", "enforced"] | None = None
    # Phase 8B-1: lists Bathroom Cleaning in the customer catalog and accepts
    # its package bookings. Keep off: its operations (validation, skills,
    # dispatch) and Worker App support are not available yet.
    bathroom_cleaning_customer_enabled: bool = False
    # M6: pincode-based customer service area (`app/service_area`,
    # docs/service_area_pincodes.md). Keep off: no Owner-approved pincode
    # list or verified boundary data exists yet. Off: the config is never
    # read and booking is unchanged. On: SERVICE_AREA_CONFIG_PATH must point
    # at a valid Owner-approved config, or the API refuses to start.
    service_area_enforcement_enabled: bool = False
    service_area_config_path: str | None = None
    # Phase 2.4C: mounts the Operations re-clean (linked follow-up job)
    # command. Keep off: no evidence storage or verification exists yet, so
    # a re-clean can never pass quality review (`app/reclean/evidence.py`);
    # with APP_ENV=production, startup refuses it until a verifier of real
    # evidence is configured (`create_app`).
    re_clean_workflow_enabled: bool = False
    # Phase 2.8C: the approved Operations contact for urgent (high/critical)
    # incidents, shown to the reporting worker. Empty (default): the API says
    # the contact is unavailable; no number is ever made up. Digits with an
    # optional leading +, spaces or hyphens.
    incident_operations_contact_phone: str = ""
    # M9a: the interactive API documentation (`/docs`, `/redoc`) and the
    # public schema (`/openapi.json`). Unset (default): served outside
    # production, never in production. `true` in production is refused;
    # `false` hides them anywhere.
    api_docs_enabled: bool | None = None
    # M9a: `Strict-Transport-Security: max-age=<n>` on every response when
    # > 0. Off (0) by default: the Owner decides the duration (start short,
    # e.g. 300, then raise). Only meaningful behind HTTPS; no
    # includeSubDomains / preload (a domain-wide decision).
    hsts_max_age_seconds: int = Field(default=0, ge=0, le=63072000)
    # M9b: which deployment this is: `development`, `staging` or
    # `production` (staging runs with APP_ENV=production too). Read ONLY by
    # `python -m app.core.config_check`, which requires the matching
    # Firebase project (F-1: development ecohomely-dev-4e198, production
    # ecohomely-app; staging has none assigned and is refused);
    # startup does not use it.
    deployment_env: str | None = None
    # Phase 2.5B/2.5C: evidence storage. `none` (default): the upload/read
    # routes answer 503 and nothing can be verified. `azure_blob`: a private
    # Azure Blob container reached with Microsoft Entra credentials (Managed
    # Identity in production) — never an account key, connection string or
    # SAS token. There is no fake/in-memory provider: test doubles are
    # injected by tests only.
    evidence_storage_provider: EvidenceStorageProvider = "none"
    # S1-T1 (I-7): the LOCAL DEVELOPMENT evidence store (`app/evidence/local_dev.py`): a throw-away folder and the
    # loopback base URL its signed requests point at (this 05). Refused when APP_ENV=production.
    evidence_local_dir: str | None = None
    evidence_local_base_url: str = "http://127.0.0.1:8000"
    # `https://<account>.blob.core.windows.net` (no path, query or key).
    evidence_azure_account_url: str | None = None
    evidence_azure_container: str = "evidence"
    # `managed_identity` (required in production) or `azure_cli` (a
    # developer's `az login`, development/test only).
    evidence_azure_credential: AzureStorageCredential = "managed_identity"
    # Client id of a USER-assigned managed identity (public identifier, not a
    # secret). Unset: the system-assigned identity.
    evidence_azure_managed_identity_client_id: str | None = None
    # Stage 4 (owner decision 20 Nov 2026): `gcs` = a private GCS bucket reached as the runtime service account (ADC, never
    # a key file); signed URLs are signed through IAM as EVIDENCE_GCS_SIGNER_EMAIL (public identifiers, not secrets).
    evidence_gcs_bucket: str | None = None
    evidence_gcs_signer_email: str | None = None
    # U7: when true, evidence submission accepts only server-verified uploads
    # and EVERY job's quality pass needs verifiable evidence. Default off
    # (development/test keep their placeholder flows). Phase 2.9A: REQUIRED
    # when APP_ENV=production, together with a real storage provider —
    # production refuses to start otherwise (`_production_is_complete`,
    # `create_app`). `mock://` is never valid evidence regardless.
    evidence_storage_required: bool = False
    evidence_upload_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=25 * 1024 * 1024)
    # Lifetime of a signed upload URL, and of a pending upload before it expires.
    evidence_upload_url_ttl_seconds: int = Field(default=600, ge=60, le=900)
    evidence_pending_upload_ttl_seconds: int = Field(default=3600, ge=300, le=86400)
    evidence_read_url_ttl_seconds: int = Field(default=300, ge=60, le=900)
    # Pending + verified uploads one job may hold.
    evidence_max_uploads_per_job: int = Field(default=50, ge=2, le=200)
    # Phase 2.5C: failed (transient) completion attempts allowed per upload;
    # then 409 `upload_retry_limit_reached` and the upload expires.
    evidence_max_completion_attempts: int = Field(default=5, ge=1, le=20)
    # How long a rejected or expired upload's raw object is kept (private,
    # never readable through the API) before the raw cleanup removes it.
    evidence_quarantine_hours: int = Field(default=72, ge=1, le=720)
    # Approved retention policy for verified evidence (read-only blockers in
    # `app/evidence/retention.py`; no deletion is implemented).
    evidence_retention_days: int = Field(default=180, ge=180, le=3650)
    # Instant contract v1 (docs/instant_api_contract_v1.md): package prices in
    # the customer catalog and `GET /customer/quote`, from the code-defined
    # price book (`app/pricing/price_book.py`). Off (default): no `price`
    # field and no quote route — responses exactly as before. Refused with
    # APP_ENV=production while any price is a PROVISIONAL placeholder.
    instant_pricing_enabled: bool = False
    # GST in basis points (1800 = 18%), applied to the price-book subtotal.
    instant_gst_rate_bps: int = Field(default=1800, ge=0, le=10000)
    # Instant contract v1: the payment provider (`app/payments/`; providers
    # only — no endpoints or persistence yet). `mock` (default): offline and
    # deterministic, refused when set with APP_ENV=production. `razorpay`:
    # needs all three RAZORPAY_* values (never committed; the key id is
    # public, the two secrets are secrets).
    payment_provider: PaymentProviderName = "mock"
    razorpay_key_id: str | None = None
    razorpay_key_secret: SecretStr | None = None
    razorpay_webhook_secret: SecretStr | None = None
    # F-2 (T-M1a): the explicit Razorpay mode. When set it must agree with the key id prefix
    # (`rzp_test_` / `rzp_live_`), and `live` is refused unless APP_ENV=production.
    razorpay_mode: Literal["test", "live"] | None = None
    # Cashfree (Instant customer payments). `cashfree` needs CASHFREE_APP_ID and CASHFREE_SECRET_KEY (a secret; the
    # webhook is signed with the same secret). `sandbox` is the default; `production` is refused unless APP_ENV=production.
    cashfree_app_id: str | None = None
    cashfree_secret_key: SecretStr | None = None
    cashfree_env: Literal["sandbox", "production"] = "sandbox"
    # T-M1a (SVC-ARE-001/002/003): the booking check reads the per-pincode statuses (migration 0028).
    # Off by default: bookings then behave exactly as before. With it on a booking must carry `pincode`.
    service_area_status_enforcement_enabled: bool = False
    # Pilot daily booking cap used when a pincode has none of its own (test default 20 per IST day).
    service_area_pilot_daily_cap_default: int = Field(default=20, ge=1, le=1000)
    # Owner address that receives the overdue-suspension alert (mock notifier only: nothing is sent).
    # Refused in production until a real out-of-hours channel exists.
    service_area_alert_recipient: str | None = None
    # Public pincode check (E-30): requests per client address per minute.
    service_area_public_rate_limit_per_minute: int = Field(default=60, ge=1, le=10000)
    # Instant contract v1: derive a new customer job's territory from its
    # booking pin through the M6 service area (exactly one active territory
    # among the enabled pincodes containing the pin; otherwise unset, for
    # Operations). Off (default): `territory_id` stays None at creation.
    # Needs SERVICE_AREA_ENFORCEMENT_ENABLED (the only pin -> territory data).
    instant_auto_territory: bool = False
    # Without the M6 service area (no boundary data yet): a new booking's territory is the ACTIVE territory coded
    # `T-<pincode>` for the pincode the app sends. The pin is not checked against it. Off (default): unchanged.
    instant_territory_from_pincode: bool = False
    # Instant Cycle 2 (Migration Batch A). Payments: a priced package booking
    # is created PAYMENT_PENDING with a provider order and becomes REQUESTED
    # once paid; adds the customer payment routes, the provider webhook and
    # the Operations payment/refund routes. Needs INSTANT_PRICING_ENABLED.
    # Off (default): bookings, responses and routes exactly as before.
    instant_payments_enabled: bool = False
    # Owner decision (Cycle 2 remaining work): an unpaid booking expires this
    # many minutes after its order is created (frozen on the payment as
    # `expires_at`). Expired bookings are cancelled by the system (reason
    # `payment_expired`, no fee) by `python -m app.payments.ops expire-unpaid`
    # and, at the latest, when a payment confirmation for them arrives (a
    # capture after expiry is refunded in full).
    instant_payment_expiry_minutes: int = Field(default=15, ge=1, le=1440)
    # T-M1b (decision D1, FIN-PAY-005): an unassigned ASAP booking is cancelled with a full automatic refund this many
    # minutes after dispatch starts (its first entry to ready_for_dispatch).
    instant_no_partner_cancel_minutes: int = Field(default=15, ge=1, le=1440)
    # T-M1b (decision D5, contract section 9): a balance or extra order expires after this many minutes (re-issued on request).
    instant_balance_order_expiry_minutes: int = Field(default=15, ge=1, le=1440)
    # T-M1b (contract E-42): the MVP books ASAP only; `timing: scheduled` is refused (422 `scheduled_not_enabled`)
    # until this is switched on (scheduled booking is after the MVP).
    instant_scheduled_booking_enabled: bool = False
    # S1-T2 (handover 10J; contract section 12; Admin W1): a scheduled booking needs at least this notice (4 h), up to
    # 30 days ahead (the booking horizon); it is released to dispatch this many hours before start (24 h); unassigned,
    # it is cancelled with a full refund this many minutes before start (60). ASAP rules are unchanged.
    instant_scheduled_min_notice_minutes: int = Field(default=240, ge=61, le=7 * 24 * 60)
    instant_scheduled_release_hours: int = Field(default=24, ge=1, le=30 * 24)
    instant_scheduled_no_partner_cancel_minutes: int = Field(default=60, ge=1, le=24 * 60)
    # S1-T2 follow-up (OD-R1-7, configurable): a partner never holds two jobs closer than this, when either is scheduled.
    instant_schedule_conflict_buffer_minutes: int = Field(default=60, ge=0, le=24 * 60)
    # S1-T3 (PROPOSED contract R1 sections 2-3): Team partners and subscription billing, each off by default. Prices are
    # PROVISIONAL test values (paise; owner input): config_check refuses production unless they are set explicitly.
    instant_teams_enabled: bool = False
    team_max_members: int = Field(default=5, ge=1, le=50)  # members besides the owner; pending invites count
    team_min_active_members: int = Field(default=1, ge=1, le=50)
    team_invite_ttl_hours: int = Field(default=72, ge=1, le=30 * 24)
    team_payee_mode: Literal["member"] = "member"  # OPEN (owner + accountant): only `member` is built
    subscription_billing_enabled: bool = False
    # TEST ONLY: partner subscriptions use the mock provider while other payments keep PAYMENT_PROVIDER. Nothing is
    # charged and the mock signature key is public, so it is refused when APP_ENV=production.
    subscription_mock_payments: bool = False
    subscription_price_solo_minor: int = Field(default=99_900, ge=1)
    subscription_price_team_minor: int = Field(default=399_900, ge=1)
    subscription_period_days: int = Field(default=365, ge=1, le=3 * 365)
    subscription_order_expiry_minutes: int = Field(default=15, ge=1, le=1440)
    subscription_renewal_window_days: int = Field(default=30, ge=0, le=365)
    # Client-confirmed Instant launch policy: subscriptions are paid; there is no
    # free-trial path in UAT or production.  The legacy path remains opt-in only
    # for isolated backwards-compatibility tests until it can be retired.
    subscription_trial_enabled: bool = False
    # S1-T4 (PROPOSED contract R1 section 4): ToLet payments and moderation, off by default. Plan values are the existing
    # live values (P-53), PROVISIONAL until the owner confirms: config_check refuses production unless set explicitly.
    tolet_enabled: bool = False
    tolet_weekly_price_minor: int = Field(default=9_900, ge=1)
    tolet_weekly_days: int = Field(default=7, ge=1, le=366)
    tolet_weekly_photo_limit: int | None = Field(default=6, ge=1, le=100)  # None = no limit
    tolet_monthly_price_minor: int = Field(default=19_900, ge=1)
    tolet_monthly_days: int = Field(default=30, ge=1, le=366)
    tolet_monthly_photo_limit: int | None = Field(default=None, ge=1, le=100)
    tolet_order_expiry_minutes: int = Field(default=15, ge=1, le=1440)
    # S1-T5 (PROPOSED contract R1 sections 5-6): reconciliation (E-157..E-159) and the KPI / W4 report reads
    # (E-160..E-164 and the console reads), each off by default. Times are IST hours for the daily scheduler tasks.
    reconciliation_enabled: bool = False
    reconciliation_daily_hour_ist: int = Field(default=2, ge=0, le=23)
    kpi_reports_enabled: bool = False
    kpi_snapshot_hour_ist: int = Field(default=3, ge=0, le=23)
    command_center_warn_minutes: int = Field(default=30, ge=1, le=24 * 60)  # E-123 `health: warn` window (CR-B-F1-5)
    reveal_grant_max_minutes: int = Field(default=120, ge=1, le=120)  # S1-T6 E-165: P4 note 11 caps a reveal at 2 h
    regular_read_model_enabled: bool = False  # ANL-RM-001: POST /internal/regular/events (service realm) and RM KPIs
    regular_online_payment_enabled: bool = False  # FIN-PAY-006 (contract 16.2): E-381 routes; off = absent (404)
    regular_order_expiry_minutes: int = Field(default=15, ge=1, le=60)  # FIN-PAY-006: a Regular order lives 15 min
    # CUS-SUB-001 (contract 16.1, E-380): AMC, pay per visit. Off = routes absent and no `amc_visit_create` task.
    customer_subscriptions_enabled: bool = False
    amc_visit_create_days_ahead: int = Field(default=7, ge=1, le=29)  # within the 30-day booking horizon
    amc_visit_payment_expiry_minutes: int = Field(default=15, ge=1, le=1440)  # OPEN (T-170): normal 15 min rule
    amc_pause_max_days: int = Field(default=90, ge=1, le=365)  # OPEN (T-170): pause rules are settings
    # Marketing & Growth (handover 10N, contract 17). Off = every marketing route and task absent.
    marketing_enabled: bool = False
    social_media_tool_url: str = ""  # E-398: the Postiz URL (https, no credentials, no query); empty = tile hidden
    # Contract 17.1 (E-354): the campaign sender. Only the mock exists, so production refuses this switch.
    marketing_campaign_send_enabled: bool = False
    marketing_max_per_person_per_7d: int = Field(default=2, ge=1, le=14)
    marketing_quiet_start_hour: int = Field(default=21, ge=0, le=23)  # IST; sends due inside wait for the end hour
    marketing_quiet_end_hour: int = Field(default=9, ge=0, le=23)
    marketing_sends_per_minute: int = Field(default=60, ge=1, le=1000)
    marketing_audience_alarm: int = Field(default=1000, ge=1)  # above it the campaign is stopped, never sent
    # Handover v1.32 10P (D13 leads): phone erased this long after a lead is closed/converted (OPEN, T-184); SLA.
    lead_retention_days: int = Field(default=90, ge=1, le=365)
    lead_first_contact_hours: int = Field(default=24, ge=1, le=168)
    # Handover v1.32 10P (D14): conversations inbox, case-scoped chat oversight (max 2 h, P4 note 11), reports/blocks.
    communication_hub_enabled: bool = False
    chat_oversight_max_minutes: int = Field(default=120, ge=1, le=120)
    # Handover v1.32 10P item 4 (OS 3.8): dynamic content (staff two-person publish; public slot reads and counters).
    dynamic_content_enabled: bool = False
    # Contract 17.2 (coupons; with MARKETING_ENABLED). Smallest discounted total: no production default (OPEN, T-190).
    coupons_enabled: bool = False
    coupon_attempts_per_hour: int = Field(default=5, ge=1, le=60)
    coupon_min_payable_minor: int | None = Field(default=None, ge=1)
    # Contract 17.3 (referrals; with MARKETING_ENABLED + COUPONS_ENABLED). Reward amount: no production default (OPEN).
    referrals_enabled: bool = False
    referral_hold_days: int = Field(default=14, ge=1, le=90)  # OPEN (T-195)
    referral_reward_minor: int | None = Field(default=None, ge=1)
    referral_reward_referred: bool = False
    referral_reward_valid_days: int = Field(default=90, ge=1, le=365)
    referral_reward_min_order_minor: int = Field(default=0, ge=0)
    referral_max_rewards_per_referrer: int = Field(default=10, ge=1, le=1000)  # OPEN (T-195)
    # CR-A7 (handover 10I): visit time of an ASAP booking sent without `scheduled_at` (minutes from now). Decided
    # conservatively (booking lead 60 + validation margin); OPEN for the owner.
    instant_asap_lead_minutes: int = Field(default=120, ge=61, le=24 * 60)
    # Cancellation: the customer preview/cancel routes and the Operations
    # cancel / no-show commands; new customer bookings freeze the policy
    # (`app/cancellations/policy.py`; NO fee is active). Off: absent (404).
    instant_cancellation_enabled: bool = False
    # Instant Cycle 3 (docs/instant_cycle3_contract.md, migration 0025). Every
    # flag defaults to off; off, routes are absent (404) and responses unchanged.
    # OTP: customer-issued start/completion codes gate confirm-scope and evidence.
    instant_otp_enabled: bool = False
    instant_otp_pepper: SecretStr | None = None  # HMAC key; production refuses the public dev pepper
    instant_otp_ttl_minutes: int = Field(default=10, ge=1, le=60)
    instant_otp_max_attempts: int = Field(default=5, ge=1, le=10)
    instant_otp_max_issues: int = Field(default=5, ge=1, le=20)
    instant_otp_issue_cooldown_seconds: int = Field(default=30, ge=0, le=600)
    # Device tokens, notification outbox and in-app feeds. `mock` never sends a
    # push (deliveries are `simulated`); `fcm` needs a service-account file.
    instant_notifications_enabled: bool = False
    notification_provider: Literal["mock", "fcm"] = "mock"
    fcm_credentials_file: str | None = None
    # T2-M1: the service realm for `/internal/...` (E-130 consent check). `none`: not mounted. `google`: Google-signed
    # service-account identity tokens with this audience from one of these accounts (public identifiers).
    # `dev`: the unsigned `dev-service:<name>` token, development/test only (refused in production).
    internal_service_auth_provider: Literal["none", "google", "dev"] = "none"
    internal_service_audience: str | None = None
    internal_service_allowed_emails: str = ""
    # Priced extra-work proposals with customer approval (never charged in Cycle 3).
    # Job room: customer progress view, job chat, reschedule before dispatch, partner performance.
    instant_job_room_enabled: bool = False
    # Tips and partner withdrawals (owner, 2026-12-28). The bank key is a Fernet key kept only in the environment.
    instant_wallet_enabled: bool = False
    wallet_bank_key: SecretStr | None = None
    tip_min_minor: int = Field(default=1_000, ge=100)
    tip_max_minor: int = Field(default=500_000, ge=100, le=10_000_000)
    instant_extra_work_enabled: bool = False
    instant_extra_work_max_minor: int = Field(default=500_000, ge=100, le=10_000_000)
    # Automated dispatch sweep (`python -m app.autodispatch.ops run`).
    instant_auto_dispatch_enabled: bool = False
    instant_offer_ttl_minutes: int = Field(default=5, ge=1, le=240)  # T-M1b (contract section 9, BKD-INS-016): 5 min per partner
    instant_auto_dispatch_max_attempts: int = Field(default=5, ge=1, le=50)
    # Worker onboarding / KYC review.
    instant_worker_onboarding_enabled: bool = False
    instant_kyc_required_documents: str = "aadhaar,bank,photo"
    # T-M2b (contract S1, WRK-GAT-001): the onboarding gate order is enforced by the server; staff decide gates 3, 5 and 6
    # as three different people. Off keeps the earlier unordered routes (development only); `config_check` refuses a
    # production deployment with onboarding or activation on and this off.
    instant_gates_enforced: bool = False
    subscription_trial_days: int = Field(default=7, ge=1, le=90)  # used only when SUBSCRIPTION_TRIAL_ENABLED=true
    # T-M2b (E-04, handover 10H): the KYC file store. `local_dev` = files in a throw-away folder with the encryption hook
    # as a placeholder; there is no production adapter yet (Google Cloud Storage later), so production refuses `local_dev`.
    kyc_storage_provider: Literal["none", "local_dev", "gcs"] = "none"  # Stage 4: `gcs` adapter (app/kyc/gcs.py)
    kyc_local_dir: str | None = None
    kyc_gcs_bucket: str | None = None  # its own private bucket (Stage 4, owner decision 20 Nov 2026)
    kyc_upload_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=10 * 1024 * 1024)
    kyc_retention_days: int | None = Field(default=None, ge=1, le=3650)  # legal sets the real value; required with a store
    kyc_pending_upload_ttl_minutes: int = Field(default=60, ge=5, le=1440)
    # T-M2b (contract S7, D3): arrival radius, tracking window and the share-trip link base (all test values, configurable).
    instant_arrival_radius_m: int = Field(default=150, ge=10, le=2000)
    tracking_point_max_age_seconds: int = Field(default=120, ge=10, le=3600)  # older points are refused (point_too_old)
    tracking_min_interval_seconds: int = Field(default=10, ge=0, le=300)  # at most one location call per job in this time
    tracking_mock_speed_kmh: int = Field(default=20, ge=1, le=120)  # the mock ETA: straight-line distance at this speed
    public_share_base_url: str = "http://127.0.0.1:8000"  # E-63: the production host is an owner input (OPEN)
    # T-M3 (all TEST values, owner confirms later): ratings (D4: two-way, 7 days; tags are configurable) and the provisional
    # call-out fee kept when a customer cancels after the partner started travelling (D6; paise).
    # T-I: a local server may carry a movable TEST CLOCK for the E2E proof (`/dev/test-clock`); never in production.
    test_clock_enabled: bool = False
    # T-I (contract E-124/E-125; decided baselines, business hours PROPOSED: the owner confirms): the support SLA.
    support_first_response_business_hours: int = Field(default=2, ge=1, le=48)
    support_resolution_hours: int = Field(default=48, ge=1, le=720)
    support_safety_minutes: int = Field(default=15, ge=1, le=240)
    support_business_start_hour: int = Field(default=9, ge=0, le=23)
    support_business_end_hour: int = Field(default=18, ge=1, le=24)
    support_business_days: int = Field(default=6, ge=1, le=7)  # 6 = Monday to Saturday
    rating_window_days: int = Field(default=7, ge=1, le=90)
    rating_tags: str = "on_time,polite,clean_work,fair_price,professional"
    instant_call_out_fee_minor: int = Field(default=15_000, ge=0, le=10_000_000)
    # T2-M4 (contract S15): earnings ledger reads, weekly payout close and two-person payout batches. The ledger credit
    # itself is always recorded on job completion (a fact at the versioned fee table); this flag mounts E-111..E-117
    # and allows the week close. Production refuses it while the fee table is PROVISIONAL (fees are owner input).
    instant_payouts_enabled: bool = False
    payout_minimum_minor: int = Field(default=10_000, ge=0, le=10_000_000)  # Rs 100 (FIN-PAY-004), a test value
    payout_hold_hours: int = Field(default=24, ge=0, le=720)  # IAM-MPN-003: after a bank or MPIN change
    # T2-M5 (contract S14): SOS for customers and partners, acknowledgement within SOS_ACK_MINUTES, then a mock SMS to
    # each on-call number. Only the mock SMS exists, so production refuses it (like the alert escalation).
    instant_sos_enabled: bool = False
    sos_ack_minutes: int = Field(default=2, ge=1, le=60)
    sos_ops_line_phone: str = ""  # E.164; the operations line gets a mock SMS per SOS (test value)
    sos_oncall_phones: str = ""  # comma-separated E.164 numbers for the escalation (test values)
    sos_ops_head_phones: str = ""  # REVIEW_S1 H5: comma-separated E.164; an SOS open over 2 h alerts them (test values)
    # T2-M6 (contract S5): `trial_ending` is queued once when a Solo trial ends within this many hours (a test value).
    trial_ending_notice_hours: int = Field(default=24, ge=1, le=168)
    # Computed Operations alerts (read-only).
    instant_operations_alerts_enabled: bool = False

    # --- Instant Cycle 4 (docs/instant_cycle4_contract.md); every flag defaults off. ---
    # Ops-controlled activation: approval creates an INACTIVE worker; Ops activate.
    instant_worker_activation_enabled: bool = False
    # One scheduler process for offer expiry, auto dispatch, delivery and escalation.
    instant_scheduler_enabled: bool = False
    scheduler_dispatch_interval_seconds: int = Field(default=60, ge=10, le=3600)
    scheduler_offer_expiry_interval_seconds: int = Field(default=60, ge=10, le=3600)
    scheduler_deliver_interval_seconds: int = Field(default=30, ge=10, le=3600)
    scheduler_escalation_interval_seconds: int = Field(default=60, ge=10, le=3600)
    # Alert board with acknowledgement.
    instant_alert_acks_enabled: bool = False
    # Escalation (preparation): no defaults for the policy values — Owner decisions.
    instant_alert_escalation_enabled: bool = False
    instant_alert_escalation_after_minutes: int | None = Field(default=None, ge=1, le=1440)
    instant_alert_oncall_recipients: str = ""

    @field_validator("instant_otp_pepper")
    @classmethod
    def _otp_pepper_length(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 32:
            raise ValueError("INSTANT_OTP_PEPPER must be at least 32 characters")
        return value

    @field_validator("instant_kyc_required_documents")
    @classmethod
    def _kyc_documents_known(cls, value: str) -> str:
        known = {"aadhaar", "pan", "bank", "photo", "police", "tool_kit"}
        listed = [v.strip() for v in value.split(",") if v.strip()]
        if not listed or any(v not in known for v in listed):
            raise ValueError("INSTANT_KYC_REQUIRED_DOCUMENTS must list document types among aadhaar, pan, bank, "
                             "photo, police, tool_kit")
        return ",".join(listed)

    @model_validator(mode="after")
    def _cycle3_fails_closed(self) -> "Settings":
        """Cycle 3: production never runs OTPs on the public dev pepper, never
        'notifies' through the mock provider, and FCM needs its credentials."""
        if self.app_env == "production" and self.instant_otp_enabled and self.instant_otp_pepper is None:
            raise ValueError("INSTANT_OTP_ENABLED needs INSTANT_OTP_PEPPER when APP_ENV=production")
        if self.notification_provider == "fcm" and not (self.fcm_credentials_file or "").strip():
            raise ValueError("FCM_CREDENTIALS_FILE is required when NOTIFICATION_PROVIDER=fcm")
        if (self.app_env == "production" and self.instant_notifications_enabled
                and self.notification_provider != "fcm"):
            raise ValueError("INSTANT_NOTIFICATIONS_ENABLED needs NOTIFICATION_PROVIDER=fcm when APP_ENV=production")
        return self

    @model_validator(mode="after")
    def _internal_service_auth_fails_closed(self) -> "Settings":
        """T2-M1: the internal service realm is either complete or refused; the dev token never in production."""
        if self.internal_service_auth_provider == "dev" and self.app_env == "production":
            raise ValueError("INTERNAL_SERVICE_AUTH_PROVIDER=dev is refused when APP_ENV=production")
        if self.internal_service_auth_provider == "google":
            emails = [e.strip() for e in self.internal_service_allowed_emails.split(",") if e.strip()]
            if not (self.internal_service_audience or "").strip() or not emails:
                raise ValueError("INTERNAL_SERVICE_AUDIENCE and INTERNAL_SERVICE_ALLOWED_EMAILS are required when "
                                 "INTERNAL_SERVICE_AUTH_PROVIDER=google")
        return self

    @model_validator(mode="after")
    def _cycle4_fails_closed(self) -> "Settings":
        """Cycle 4: escalation needs its (Owner-decided) delay and recipients, and
        production refuses it until a real out-of-hours channel exists."""
        if self.instant_alert_escalation_enabled:
            if self.instant_alert_escalation_after_minutes is None or not self.oncall_recipients:
                raise ValueError("INSTANT_ALERT_ESCALATION_ENABLED needs INSTANT_ALERT_ESCALATION_AFTER_MINUTES and "
                                 "INSTANT_ALERT_ONCALL_RECIPIENTS")
            if self.app_env == "production":
                raise ValueError("INSTANT_ALERT_ESCALATION_ENABLED is not available when APP_ENV=production: no "
                                 "out-of-hours channel is configured yet (mock only)")
        return self

    @property
    def oncall_recipients(self) -> tuple[str, ...]:
        return tuple(r.strip() for r in self.instant_alert_oncall_recipients.split(",") if r.strip())

    @property
    def kyc_required_documents(self) -> tuple[str, ...]:
        return tuple(self.instant_kyc_required_documents.split(","))

    @property
    def rating_tag_list(self) -> tuple[str, ...]:
        return tuple(t.strip() for t in self.rating_tags.split(",") if t.strip())

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("log_format", mode="before")
    @classmethod
    def _lower_log_format(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("database_url")
    @classmethod
    def _require_postgres(cls, value: str) -> str:
        if value.startswith("postgresql://"):
            # Railway exposes PostgreSQL URLs in the generic libpq form.  This
            # application deliberately uses psycopg 3, so make the SQLAlchemy
            # driver explicit rather than relying on its psycopg2 default.
            value = "postgresql+psycopg://" + value.removeprefix("postgresql://")
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError("DATABASE_URL must be a PostgreSQL URL (postgresql+psycopg://...)")
        return value

    @model_validator(mode="after")
    def _database_tls_in_production(self) -> "Settings":
        """Phase 2.7: production talks to a remote PostgreSQL over TLS only
        (`sslmode=require`, `verify-ca` or `verify-full` in DATABASE_URL); a
        loopback database needs no TLS. The URL is never echoed (it holds the
        password)."""
        if self.app_env != "production":
            return self
        from sqlalchemy.engine import make_url

        try:
            url = make_url(self.database_url)
        except Exception:  # noqa: BLE001 - never echo the URL
            raise ValueError("DATABASE_URL cannot be parsed") from None
        if (url.host or "").lower() in ("localhost", "127.0.0.1", "::1"):
            return self
        if url.query.get("sslmode") not in ("require", "verify-ca", "verify-full"):
            raise ValueError("DATABASE_URL must set sslmode=require (or verify-ca / verify-full) "
                             "when APP_ENV=production")
        return self

    @model_validator(mode="after")
    def _no_dev_auth_in_production(self) -> "Settings":
        if self.app_env == "production" and self.enable_dev_auth:
            raise ValueError("ENABLE_DEV_AUTH must not be enabled when APP_ENV=production")
        return self

    @field_validator("firebase_accepted_signin_kinds", "worker_firebase_accepted_signin_kinds")
    @classmethod
    def _signin_kinds_known(cls, value: str, info: ValidationInfo) -> str:
        listed = [v.strip().lower() for v in value.split(",") if v.strip()]
        if not listed or any(v not in FIREBASE_SIGNIN_KINDS for v in listed):
            raise ValueError(f"{(info.field_name or '').upper()} must list sign-in kinds among phone, custom")
        return ",".join(dict.fromkeys(listed))

    @property
    def accepted_signin_kinds(self) -> tuple[str, ...]:
        """Customer API (FIREBASE_ACCEPTED_SIGNIN_KINDS)."""
        return tuple(self.firebase_accepted_signin_kinds.split(","))

    @property
    def worker_accepted_signin_kinds(self) -> tuple[str, ...]:
        """Worker API (WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS, R1-FU1)."""
        return tuple(self.worker_firebase_accepted_signin_kinds.split(","))

    @model_validator(mode="after")
    def _customer_auth_fails_closed(self) -> "Settings":
        """Module 55E-1: a misconfigured customer identity refuses to start —
        it never boots and answers 503 later."""
        if self.customer_auth_provider == "firebase" and not (self.firebase_project_id or "").strip():
            raise ValueError("FIREBASE_PROJECT_ID is required when CUSTOMER_AUTH_PROVIDER=firebase")
        if self.app_env == "production":
            if self.customer_auth_provider != "firebase":
                raise ValueError("CUSTOMER_AUTH_PROVIDER must be firebase when APP_ENV=production")
            if (self.firebase_auth_emulator_host or "").strip():
                raise ValueError("FIREBASE_AUTH_EMULATOR_HOST must not be set when APP_ENV=production")
        return self

    @model_validator(mode="after")
    def _r1_identity_fails_closed(self) -> "Settings":
        """R1 identity: production states the accepted sign-in kinds
        explicitly (never by default) and checks revocation on sensitive
        routes (O-5). F-1 / R-5: the production Firebase project is never
        used outside APP_ENV=production, so a development or test API can
        never accept production sign-ins."""
        if self.app_env == "production":
            if "firebase_accepted_signin_kinds" not in self.model_fields_set:
                raise ValueError("FIREBASE_ACCEPTED_SIGNIN_KINDS must be set explicitly when APP_ENV=production "
                                 "(phone, custom, or phone,custom)")
            if (self.worker_auth_provider == "firebase"
                    and "worker_firebase_accepted_signin_kinds" not in self.model_fields_set):
                raise ValueError("WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS must be set explicitly when APP_ENV=production "
                                 "and WORKER_AUTH_PROVIDER=firebase (phone, custom, or phone,custom)")
            if not self.firebase_check_revoked:
                raise ValueError("FIREBASE_CHECK_REVOKED must be true when APP_ENV=production: sensitive routes "
                                 "check Firebase session revocation")
        else:
            for name, value in (("FIREBASE_PROJECT_ID", self.firebase_project_id),
                                ("WORKER_FIREBASE_PROJECT_ID", self.worker_firebase_project_id)):
                if (value or "").strip() == PRODUCTION_FIREBASE_PROJECT_ID:
                    raise ValueError(f"{name} must not be the production Firebase project "
                                     f"{PRODUCTION_FIREBASE_PROJECT_ID} unless APP_ENV=production")
        return self

    @model_validator(mode="after")
    def _worker_and_staff_auth_fail_closed(self) -> "Settings":
        """Phase 2: a selected provider without its configuration refuses to
        start. (Dev worker/staff tokens need ENABLE_DEV_AUTH, which
        production already refuses.)"""
        if self.worker_auth_provider == "firebase" and not (self.worker_firebase_project_id or "").strip():
            raise ValueError("WORKER_FIREBASE_PROJECT_ID is required when WORKER_AUTH_PROVIDER=firebase")
        if self.staff_auth_provider == "entra":
            missing = [name for name, value in (("ENTRA_TENANT_ID", self.entra_tenant_id),
                                                ("ENTRA_API_AUDIENCE", self.entra_api_audience),
                                                ("ENTRA_REQUIRED_SCOPE", self.entra_required_scope))
                       if not (value or "").strip()]
            if missing:
                raise ValueError(f"{', '.join(missing)} required when STAFF_AUTH_PROVIDER=entra")
        return self

    @model_validator(mode="after")
    def _firebase_staff_and_scoping_fail_closed(self) -> "Settings":
        """T2-M2: Firebase staff sign-in needs its project (never the production project outside production); the
        test-only TOTP fallback (contract D8) exists only against the local Auth emulator of a `demo-*` project;
        department scoping resolves to `enforced` unless this is a loopback development/test API (T-4 interim)."""
        loopback = self.api_host.strip().lower() in LOOPBACK_API_HOSTS
        project = (self.staff_firebase_project_id or "").strip()
        if self.staff_auth_provider == "firebase":
            if not project:
                raise ValueError("STAFF_FIREBASE_PROJECT_ID is required when STAFF_AUTH_PROVIDER=firebase")
            if project == PRODUCTION_FIREBASE_PROJECT_ID and self.app_env != "production":
                raise ValueError(f"STAFF_FIREBASE_PROJECT_ID must not be the production Firebase project "
                                 f"{PRODUCTION_FIREBASE_PROJECT_ID} unless APP_ENV=production")
            if self.app_env == "production":  # T2-M3 (handover 10G): every condition, explicitly
                if not self.staff_firebase_production_enabled:
                    raise ValueError("STAFF_AUTH_PROVIDER=firebase in production needs "
                                     "STAFF_FIREBASE_PRODUCTION_ENABLED=true (explicit opt-in)")
                if project != PRODUCTION_FIREBASE_PROJECT_ID:
                    raise ValueError(f"STAFF_FIREBASE_PROJECT_ID must be the production Firebase project "
                                     f"{PRODUCTION_FIREBASE_PROJECT_ID} when APP_ENV=production")
                if "staff_firebase_check_revoked" in self.model_fields_set and not self.staff_firebase_check_revoked:
                    raise ValueError("STAFF_FIREBASE_CHECK_REVOKED must be true for Firebase staff sign-in when "
                                     "APP_ENV=production")
                # G1 (handover 10I): revocation checking is ON whenever APP_ENV=production, set or not.
                self.staff_firebase_check_revoked = True
                missing = [name for name, value in (("ENTRA_TENANT_ID", self.entra_tenant_id),
                                                    ("ENTRA_API_AUDIENCE", self.entra_api_audience),
                                                    ("ENTRA_REQUIRED_SCOPE", self.entra_required_scope))
                           if not (value or "").strip()]
                if missing and self.staff_entra_enabled:  # IAM-STF-007: not needed once Entra is switched off
                    raise ValueError(f"{', '.join(missing)} required with Firebase staff sign-in in production: "
                                     "Microsoft Entra stays accepted for Instant Ops (or STAFF_ENTRA_ENABLED=false)")
        elif self.staff_firebase_production_enabled or self.staff_firebase_check_revoked:
            raise ValueError("STAFF_FIREBASE_PRODUCTION_ENABLED / STAFF_FIREBASE_CHECK_REVOKED need "
                             "STAFF_AUTH_PROVIDER=firebase")
        if not self.staff_entra_enabled and self.staff_auth_provider == "entra":  # IAM-STF-007: fail closed
            raise ValueError("STAFF_ENTRA_ENABLED=false needs STAFF_AUTH_PROVIDER=firebase (Entra would be the only "
                             "staff sign-in)")
        if self.staff_single_admin_enabled and (
                self.app_env == "production" or self.staff_auth_provider != "firebase"
                or not (project == "ecohomely-dev-4e198" or project.startswith("demo-"))):
            raise ValueError("STAFF_SINGLE_ADMIN_ENABLED is for Firebase staff sign-in on the development project, "
                             "never production")
        if self.staff_password_only_enabled and (
                self.app_env == "production" or self.staff_auth_provider != "firebase"
                or not (project == "ecohomely-dev-4e198" or project.startswith("demo-"))):
            raise ValueError("STAFF_PASSWORD_ONLY_ENABLED is for Firebase staff sign-in on the development project, "
                             "never production")
        if self.staff_totp_fallback_enabled:
            emulator = (self.firebase_auth_emulator_host or "").strip().lower()
            if self.app_env == "production":
                raise ValueError("STAFF_TOTP_FALLBACK_ENABLED is refused when APP_ENV=production (test-only, D8)")
            if self.staff_auth_provider != "firebase":
                raise ValueError("STAFF_TOTP_FALLBACK_ENABLED needs STAFF_AUTH_PROVIDER=firebase")
            if not project.startswith("demo-"):
                raise ValueError("STAFF_TOTP_FALLBACK_ENABLED needs a demo-* STAFF_FIREBASE_PROJECT_ID (local emulator)")
            if emulator.rsplit(":", 1)[0].strip("[]") not in LOOPBACK_API_HOSTS:
                raise ValueError("STAFF_TOTP_FALLBACK_ENABLED needs FIREBASE_AUTH_EMULATOR_HOST on a loopback address")
            if not loopback:
                raise ValueError("STAFF_TOTP_FALLBACK_ENABLED needs API_HOST to be a loopback address")
        if self.staff_department_scoping is None:
            self.staff_department_scoping = (
                "interim" if self.app_env != "production" and loopback else "enforced")
        elif self.staff_department_scoping == "interim" and (self.app_env == "production" or not loopback):
            raise ValueError("STAFF_DEPARTMENT_SCOPING=interim (decision T-4) is accepted only for development/test "
                             "on a loopback API_HOST")
        return self

    @model_validator(mode="after")
    def _local_staff_login_is_loopback_development_only(self) -> "Settings":
        """T-M1b: `STAFF_AUTH_PROVIDER=local` (a dev-only staff sign-in without a real identity provider or TOTP,
        for running the Admin console against a local 05) exists only in development or test, and only while
        the API listens on a loopback address."""
        if self.staff_auth_provider == "local":
            if self.app_env == "production":
                raise ValueError("STAFF_AUTH_PROVIDER=local is refused when APP_ENV=production")
            if self.api_host.strip().lower() not in ("127.0.0.1", "localhost", "::1"):
                raise ValueError("STAFF_AUTH_PROVIDER=local needs API_HOST to be a loopback address "
                                 "(127.0.0.1, localhost or ::1)")
        return self

    @model_validator(mode="after")
    def _service_area_fails_closed(self) -> "Settings":
        """M6: enforcement without a configuration refuses to start (the
        files themselves are validated in `create_app`)."""
        if self.service_area_enforcement_enabled and not (self.service_area_config_path or "").strip():
            raise ValueError("SERVICE_AREA_CONFIG_PATH is required when SERVICE_AREA_ENFORCEMENT_ENABLED=true")
        return self

    @model_validator(mode="after")
    def _test_clock_never_in_production(self) -> "Settings":
        """T-I; REVIEW_S1 H11: the movable test clock (moving it fires the money deadlines) only for a development/test
        API on a loopback address, like the local staff sign-in; `config_check` also requires DEPLOYMENT_ENV=development."""
        if self.test_clock_enabled and self.app_env == "production":
            raise ValueError("TEST_CLOCK_ENABLED must be false when APP_ENV=production")
        if self.test_clock_enabled and self.api_host.strip().lower() not in LOOPBACK_API_HOSTS:
            raise ValueError("TEST_CLOCK_ENABLED needs API_HOST to be a loopback address (127.0.0.1, localhost or ::1)")
        return self

    @model_validator(mode="after")
    def _kyc_store_fails_closed(self) -> "Settings":
        """T-M2b (handover 10H): a KYC store needs its folder and a retention value; the local development adapter and
        its placeholder encryption never run in production (the Google Cloud Storage adapter is a later task and legal
        sets the retention)."""
        if self.kyc_storage_provider == "none":
            return self
        if self.app_env == "production":
            # Stage 4: the GCS adapter exists, but production still needs a real encryptor behind the hook and the
            # legal retention; `local_dev` is never allowed there.
            raise ValueError("KYC_STORAGE_PROVIDER must be none when APP_ENV=production: no real KYC encryptor exists "
                             "yet and legal has not set the retention (only gcs will be accepted then)")
        if self.kyc_storage_provider == "gcs":
            from app.evidence.gcs import valid_bucket_name

            if not valid_bucket_name((self.kyc_gcs_bucket or "").strip()):
                raise ValueError("KYC_GCS_BUCKET (a valid bucket name) is required with KYC_STORAGE_PROVIDER=gcs")
        elif not (self.kyc_local_dir or "").strip():
            raise ValueError("KYC_LOCAL_DIR is required with KYC_STORAGE_PROVIDER=local_dev")
        if self.kyc_retention_days is None:
            raise ValueError("KYC_RETENTION_DAYS is required with a KYC store (legal sets the real value)")
        return self

    @model_validator(mode="after")
    def _status_enforcement_needs_the_boundary_check(self) -> "Settings":
        """F1 (handover 10F): a customer names the booking pincode; the status check is only as good as the check
        that the named pincode is where the customer is. So the per-pincode status enforcement requires the
        boundary check (SERVICE_AREA_ENFORCEMENT_ENABLED)."""
        if self.service_area_status_enforcement_enabled and not self.service_area_enforcement_enabled:
            raise ValueError("SERVICE_AREA_STATUS_ENFORCEMENT_ENABLED requires SERVICE_AREA_ENFORCEMENT_ENABLED=true: "
                             "the pincode a customer names must be checked against their location")
        return self

    @property
    def sos_oncall_phone_list(self) -> tuple[str, ...]:
        return tuple(p.strip() for p in self.sos_oncall_phones.split(",") if p.strip())

    @model_validator(mode="after")
    def _sos_fails_closed(self) -> "Settings":
        """T2-M5: SOS needs its on-call numbers (E.164); only the mock SMS exists, so never in production."""
        if not self.instant_sos_enabled:
            return self
        if self.app_env == "production":
            raise ValueError("INSTANT_SOS_ENABLED is not available when APP_ENV=production: only the mock SMS exists")
        phones = [*self.sos_oncall_phone_list, *([self.sos_ops_line_phone.strip()] if self.sos_ops_line_phone.strip()
                                                 else []),
                  *(p.strip() for p in self.sos_ops_head_phones.split(",") if p.strip())]  # H5 (T2)
        if not self.sos_oncall_phone_list or any(not re.fullmatch(r"\+[1-9]\d{7,14}", p) for p in phones):
            raise ValueError("INSTANT_SOS_ENABLED needs SOS_ONCALL_PHONES (and an optional SOS_OPS_LINE_PHONE) as "
                             "E.164 numbers")
        return self

    @model_validator(mode="after")
    def _wallet_fail_closed(self) -> "Settings":
        """Withdrawals and weekly payouts would pay the same money twice; production waits for the real fee table."""
        if self.instant_wallet_enabled and self.instant_payouts_enabled:
            raise ValueError("INSTANT_WALLET_ENABLED and INSTANT_PAYOUTS_ENABLED may not both be true.")
        if self.instant_wallet_enabled and self.app_env == "production":
            from app.earnings.fee_table import has_provisional_fees

            if has_provisional_fees():
                raise ValueError("INSTANT_WALLET_ENABLED may not be true in production: the partner fees are provisional.")
        return self

    @model_validator(mode="after")
    def _payouts_fail_closed(self) -> "Settings":
        """T2-M4: no payouts in production at PROVISIONAL test fees (FIN-EAR-001: fee amounts are owner input)."""
        if self.app_env == "production" and self.instant_payouts_enabled:
            from app.earnings.fee_table import has_provisional_fees

            if has_provisional_fees():
                raise ValueError("INSTANT_PAYOUTS_ENABLED may not be true when APP_ENV=production: the partner fee "
                                 "table holds PROVISIONAL test fees")
        return self

    @model_validator(mode="after")
    def _instant_pricing_fails_closed(self) -> "Settings":
        """Instant contract v1: production never shows placeholder prices."""
        if self.app_env == "production" and self.instant_pricing_enabled:
            from app.pricing.price_book import has_provisional_prices

            if has_provisional_prices():
                raise ValueError("INSTANT_PRICING_ENABLED must not be true when APP_ENV=production while the "
                                 "price book holds PROVISIONAL placeholder prices")
        if self.app_env == "production" and self.customer_subscriptions_enabled:  # CUS-SUB-001: as D7 for prices
            from app.amc.plans import has_provisional_plans

            if has_provisional_plans():
                raise ValueError("CUSTOMER_SUBSCRIPTIONS_ENABLED must not be true when APP_ENV=production while an "
                                 "AMC plan or its package price is PROVISIONAL or unset")
        url = (self.social_media_tool_url or "").strip()
        if url:  # contract 17.6 (E-398): https only, no userinfo, no query string or fragment
            from urllib.parse import urlsplit

            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query \
                    or parts.fragment or "@" in parts.netloc:
                raise ValueError("SOCIAL_MEDIA_TOOL_URL must be an https:// URL without credentials, query or fragment")
        if self.app_env == "production" and self.marketing_campaign_send_enabled:  # contract 17.1: no mock in prod
            raise ValueError("MARKETING_CAMPAIGN_SEND_ENABLED must not be true when APP_ENV=production: only the "
                             "mock campaign sender exists")
        if self.app_env == "production" and self.coupons_enabled and self.coupon_min_payable_minor is None:
            raise ValueError("COUPONS_ENABLED needs COUPON_MIN_PAYABLE_MINOR when APP_ENV=production (owner amount)")
        if self.app_env == "production" and self.referrals_enabled and self.referral_reward_minor is None:
            raise ValueError("REFERRALS_ENABLED needs REFERRAL_REWARD_MINOR when APP_ENV=production (owner amount)")
        return self

    @model_validator(mode="after")
    def _payment_provider_fails_closed(self) -> "Settings":
        """Instant contract v1: `razorpay` without its configuration refuses
        to start; so does an explicitly selected `mock` in production. (The
        default `mock` is not wired to anything yet, so an existing
        production configuration still starts; `build_payment_provider`
        refuses to build the mock there.) Values are never echoed."""
        if self.app_env == "production" and self.subscription_mock_payments:
            raise ValueError("SUBSCRIPTION_MOCK_PAYMENTS is refused when APP_ENV=production")
        if self.payment_provider == "razorpay":
            missing = [name for name, value in (
                ("RAZORPAY_KEY_ID", self.razorpay_key_id),
                ("RAZORPAY_KEY_SECRET", self.razorpay_key_secret.get_secret_value()
                 if self.razorpay_key_secret else None),
                ("RAZORPAY_WEBHOOK_SECRET", self.razorpay_webhook_secret.get_secret_value()
                 if self.razorpay_webhook_secret else None)) if not (value or "").strip()]
            if missing:
                raise ValueError(f"{', '.join(missing)} required when PAYMENT_PROVIDER=razorpay")
        elif self.payment_provider == "cashfree":
            missing = [name for name, value in (
                ("CASHFREE_APP_ID", self.cashfree_app_id),
                ("CASHFREE_SECRET_KEY", self.cashfree_secret_key.get_secret_value()
                 if self.cashfree_secret_key else None)) if not (value or "").strip()]
            if missing:
                raise ValueError(f"{', '.join(missing)} required when PAYMENT_PROVIDER=cashfree")
            if self.cashfree_env == "production" and self.app_env != "production":
                raise ValueError("CASHFREE_ENV=production is refused unless APP_ENV=production")
        elif self.app_env == "production" and "payment_provider" in self.model_fields_set:
            raise ValueError("PAYMENT_PROVIDER must not be mock when APP_ENV=production")
        return self

    @model_validator(mode="after")
    def _razorpay_live_keys_only_in_production(self) -> "Settings":
        """F-2 (FIN-PAY-002): a Razorpay LIVE-mode key id (`rzp_live_...`)
        is refused whenever APP_ENV is not production, whichever payment
        provider is selected, so a development or test API can never create
        real orders or refunds. The deployment-level rule for staging (which
        runs with APP_ENV=production) is in `config_check`. The value is
        never echoed."""
        production = self.app_env == "production"
        if not production and (is_razorpay_live_key_id(self.razorpay_key_id) or self.razorpay_mode == "live"):
            raise ValueError("live-mode Razorpay keys are refused unless APP_ENV=production: RAZORPAY_KEY_ID "
                             "must be a rzp_test_ key and RAZORPAY_MODE must not be live")
        key_id = (self.razorpay_key_id or "").strip().lower()
        if self.razorpay_mode is not None and key_id:
            expected = "rzp_live_" if self.razorpay_mode == "live" else "rzp_test_"
            if not key_id.startswith(expected):
                raise ValueError(f"RAZORPAY_MODE={self.razorpay_mode} does not match the RAZORPAY_KEY_ID "
                                 f"prefix (expected {expected}...)")
        return self

    @model_validator(mode="after")
    def _service_area_alert_not_in_production(self) -> "Settings":
        """The overdue-suspension alert has only a mock notifier: production refuses it until a real
        out-of-hours channel exists (as INSTANT_ALERT_ESCALATION_ENABLED)."""
        if self.app_env == "production" and (self.service_area_alert_recipient or "").strip():
            raise ValueError("SERVICE_AREA_ALERT_RECIPIENT is not available when APP_ENV=production: no real "
                             "alert channel exists yet")
        return self

    @model_validator(mode="after")
    def _payments_need_pricing(self) -> "Settings":
        """Instant Cycle 2: the amount charged is the frozen price, so
        payments without pricing refuse to start."""
        if self.instant_payments_enabled and not self.instant_pricing_enabled:
            raise ValueError("INSTANT_PAYMENTS_ENABLED needs INSTANT_PRICING_ENABLED=true (the amount charged is the "
                             "booking's frozen price)")
        if self.instant_payments_enabled and self.app_env == "production" \
                and self.payment_provider not in ("razorpay", "cashfree"):
            raise ValueError("INSTANT_PAYMENTS_ENABLED needs PAYMENT_PROVIDER=razorpay or cashfree when "
                             "APP_ENV=production")
        return self

    @model_validator(mode="after")
    def _auto_territory_needs_service_area(self) -> "Settings":
        """Instant contract v1: the M6 service area is the only pin ->
        territory data, so auto territory without it refuses to start."""
        if self.instant_auto_territory and not self.service_area_enforcement_enabled:
            raise ValueError("INSTANT_AUTO_TERRITORY needs SERVICE_AREA_ENFORCEMENT_ENABLED=true (the service "
                             "area is the only source of a booking's territory)")
        return self

    @model_validator(mode="after")
    def _local_evidence_store_is_local_only(self) -> "Settings":
        """S1-T1 (I-7): the local development evidence store never runs in production, needs its folder, and its signed
        requests may point only at a loopback 05 (http://127.0.0.1 / localhost / [::1], no path, query or credentials)."""
        if self.evidence_storage_provider != "local_dev":
            return self
        if self.app_env == "production":
            raise ValueError("EVIDENCE_STORAGE_PROVIDER=local_dev is not available when APP_ENV=production")
        if not (self.evidence_local_dir or "").strip():
            raise ValueError("EVIDENCE_LOCAL_DIR is required with EVIDENCE_STORAGE_PROVIDER=local_dev")
        parsed = urlsplit(self.evidence_local_base_url.strip())
        if (parsed.scheme != "http" or (parsed.hostname or "") not in ("127.0.0.1", "localhost", "::1")
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password):
            raise ValueError("EVIDENCE_LOCAL_BASE_URL must be a loopback http URL (e.g. http://127.0.0.1:8000)")
        return self

    @model_validator(mode="after")
    def _evidence_storage_fails_closed(self) -> "Settings":
        """Phase 2.5B: production may only require stored evidence with a real
        provider. (Phase 2.9A: production must also require it —
        `_production_is_complete`.)"""
        if self.app_env == "production" and self.evidence_storage_required \
                and self.evidence_storage_provider == "none":
            raise ValueError("EVIDENCE_STORAGE_REQUIRED needs a real EVIDENCE_STORAGE_PROVIDER when "
                             "APP_ENV=production")
        if self.evidence_storage_provider == "gcs":  # Stage 4: bucket and IAM signer are required (public identifiers)
            from app.evidence.gcs import SERVICE_ACCOUNT_EMAIL, valid_bucket_name

            if not valid_bucket_name((self.evidence_gcs_bucket or "").strip()):
                raise ValueError("EVIDENCE_GCS_BUCKET (a valid bucket name) is required with "
                                 "EVIDENCE_STORAGE_PROVIDER=gcs")
            if not SERVICE_ACCOUNT_EMAIL.fullmatch((self.evidence_gcs_signer_email or "").strip()):
                raise ValueError("EVIDENCE_GCS_SIGNER_EMAIL (a service account e-mail) is required with "
                                 "EVIDENCE_STORAGE_PROVIDER=gcs")
        return self

    @field_validator("evidence_azure_container")
    @classmethod
    def _azure_container_name(cls, value: str) -> str:
        if not AZURE_CONTAINER_NAME.fullmatch(value) or "--" in value:
            raise ValueError("EVIDENCE_AZURE_CONTAINER must be a valid Azure container name "
                             "(3-63 lowercase letters, digits and single hyphens)")
        return value

    @model_validator(mode="after")
    def _azure_evidence_storage(self) -> "Settings":
        """Phase 2.5C: the Azure Blob provider needs an account URL of the
        form https://<account>.blob.core.windows.net (exactly, in
        production) and, in production, Managed Identity."""
        if self.evidence_storage_provider != "azure_blob":
            return self
        url = (self.evidence_azure_account_url or "").strip()
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme != "https" or not host or parsed.path not in ("", "/") or parsed.query
                or parsed.fragment or parsed.username or parsed.password or parsed.port):
            raise ValueError("EVIDENCE_AZURE_ACCOUNT_URL must be https://<account>.blob.core.windows.net "
                             "(no path, query, port or credentials)")
        if self.app_env == "production":
            if not re.fullmatch(r"[a-z0-9]{3,24}\.blob\.core\.windows\.net", host):
                raise ValueError("EVIDENCE_AZURE_ACCOUNT_URL must be an Azure Blob endpoint "
                                 "(<account>.blob.core.windows.net) when APP_ENV=production")
            if self.evidence_azure_credential != "managed_identity":
                raise ValueError("EVIDENCE_AZURE_CREDENTIAL must be managed_identity when APP_ENV=production")
        return self

    @field_validator("incident_operations_contact_phone")
    @classmethod
    def _incident_contact_is_a_phone_number(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"\+?[0-9][0-9 -]{4,22}[0-9]", value):
            raise ValueError("INCIDENT_OPERATIONS_CONTACT_PHONE must be a phone number (digits, optional +, "
                             "spaces or hyphens)")
        return value

    @field_validator("cors_allowed_origins")
    @classmethod
    def _cors_origins_are_exact(cls, value: str) -> str:
        for origin in (o.strip() for o in value.split(",") if o.strip()):
            if not re.fullmatch(r"https?://[^/\s*?#]+", origin):
                raise ValueError("CORS_ALLOWED_ORIGINS must be exact origins (scheme://host[:port]), comma-separated")
        return value

    @model_validator(mode="after")
    def _no_api_docs_in_production(self) -> "Settings":
        if self.app_env == "production" and self.api_docs_enabled:
            raise ValueError("API_DOCS_ENABLED must not be true when APP_ENV=production: the API "
                             "documentation and schema are never public in production")
        return self

    @property
    def api_docs_served(self) -> bool:
        """M9a: whether `/docs`, `/redoc` and `/openapi.json` exist."""
        if self.api_docs_enabled is None:
            return self.app_env != "production"
        return self.api_docs_enabled and self.app_env != "production"

    @model_validator(mode="after")
    def _cors_https_in_production(self) -> "Settings":
        if self.app_env == "production" and any(o.startswith("http://") for o in self.cors_origins):
            raise ValueError("CORS_ALLOWED_ORIGINS must use https:// when APP_ENV=production")
        return self

    @model_validator(mode="after")
    def _production_is_complete(self) -> "Settings":
        """Phase 2.9A: production refuses to start rather than run degraded.

        - Workers sign in with Firebase and staff with Microsoft Entra ID: the
          `dev` worker provider and the `none` staff provider would leave the
          worker routes answering 503 and no Operations / Quality routes.
        - Evidence: only server-verified uploads in a real storage provider.
          With EVIDENCE_STORAGE_REQUIRED off, a placeholder (`mock://`)
          reference would be accepted at submission and a first visit could
          pass quality review without any real photo (Phase 2.8E, R1).

        Checked last, so an earlier, more specific refusal is reported first."""
        if self.app_env != "production":
            return self
        if self.worker_auth_provider != "firebase":
            raise ValueError("WORKER_AUTH_PROVIDER must be firebase when APP_ENV=production")
        if self.staff_auth_provider not in ("entra", "firebase"):  # T2-M3: firebase under its own rules above
            raise ValueError("STAFF_AUTH_PROVIDER must be entra or firebase when APP_ENV=production")
        if self.evidence_storage_provider == "none":
            raise ValueError("EVIDENCE_STORAGE_PROVIDER must be a real provider (gcs) when "
                             "APP_ENV=production: placeholder evidence is never accepted there")
        if self.evidence_storage_provider != "gcs":  # Stage 4 (owner decision 20 Nov 2026): Azure and local refused
            raise ValueError("EVIDENCE_STORAGE_PROVIDER must be gcs when APP_ENV=production (owner decision "
                             "OD-P3-1/2: Google Cloud Storage; azure_blob, local_dev and none are refused)")
        if not self.evidence_storage_required:
            raise ValueError("EVIDENCE_STORAGE_REQUIRED must be true when APP_ENV=production: "
                             "placeholder evidence is never accepted there")
        return self

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def dev_auth_active(self) -> bool:
        return self.enable_dev_auth and self.app_env != "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
