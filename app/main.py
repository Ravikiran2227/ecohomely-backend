"""Application factory.

Run with:  uvicorn app.main:create_app --factory   (or: python -m app)
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.api.health import migration_heads
from app.api.health import router as health_router
from app.api.production_routes import production_router
from app.auth.entra import EntraTokenVerifier
# Registers the job.completed -> partner fee listener. Must load whatever the payout switches say: the wallet reads it.
from app.earnings import ledger as _earnings_ledger  # noqa: F401
from app.auth.worker_identity import FirebaseWorkerIdentityProvider, WorkerIdentityProvider
from app.workers.operations_router import dev_router as dev_worker_identity_router
from app.quality.router import dev_router as dev_quality_router
from app.staff.router import dev_router as dev_staff_router
from app.api.v1.router import API_V1_PREFIX, api_router
from app.auth.dev_actors import ActorProvider, DevActorAuthProvider
from app.auth.dev_customer_provider import DevCustomerIdentityProvider
from app.auth.firebase_customer_provider import ROLE_CUSTOMER, FirebaseCustomerIdentityProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.auth.identity import AuthProvider
from app.core.config import Settings, get_settings
from app.customers.identity import CustomerIdentityProvider
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging
from app.core.request_context import REQUEST_ID_HEADER, RequestIdMiddleware
from app.db.session import Database
from app.dev.decisions_router import router as dev_decisions_router
from app.availability.router import dev_router as dev_operations_router
from app.customers.customer_router import router as customer_router
from app.customers.router import router as dev_customer_intake_router
from app.pricing.price_book import has_provisional_prices
from app.pricing.router import router as customer_pricing_router
from app.cancellations.router import customer_router as customer_cancellation_router
from app.cancellations.router import operations_router as dev_cancellation_operations_router
from app.payments.provider import build_payment_provider
from app.payments.router import customer_router as customer_payment_router
from app.payments.router import operations_router as dev_payment_operations_router
from app.payments.router import webhook_router as payment_webhook_router
from app.payments.views import CHECKOUT_KEY_IDS
from app.dispatch.operations_router import router as dev_dispatch_context_router
from app.dispatch.router import router as dev_dispatch_router
from app.eligibility.router import dev_router as dev_eligibility_router
from app.intake.operations_router import router as dev_intake_operations_router
from app.jobs.operations_router import router as dev_jobs_router
from app.offers.operations_router import router as dev_offers_router
from app.evidence.router import operations_dev_router as dev_evidence_operations_router
from app.evidence.router import quality_dev_router as dev_evidence_quality_router
from app.evidence.router import worker_router as evidence_worker_router
from app.evidence.service import EvidenceLimits
from app.evidence.storage import EvidenceStorage
from app.evidence.verifier import PersistedEvidenceVerifier
from app.incidents.router import dev_operations_router as dev_incident_operations_router
from app.scope_changes.router import dev_operations_router as dev_scope_change_operations_router
from app.reclean.evidence import EvidenceVerifier, NoEvidenceStore
from app.reclean.operations_router import issues_router as dev_quality_issues_router
from app.reclean.operations_router import router as dev_re_clean_router
from app.schedule.router import dev_router as dev_schedule_router
from app.service_area.config import ServiceAreaConfigError, load_service_area
from app.auth.local_staff import LocalStaffVerifier
from app.service_area.router import customer_router as service_area_customer_router
from app.service_area.router import public_router as service_area_public_router
from app.territories.router import dev_router as dev_territories_router
from app.training.router import dev_router as dev_training_router

logger = logging.getLogger(__name__)

_UNSET = object()


def _revocation_credential(settings: Settings) -> Any:
    """R1 identity (O-5): the credential for revocation-checked verification
    on sensitive routes — Application Default Credentials of the runtime
    identity (loaded lazily on the first sensitive request; nothing is read
    or connected at startup). None while FIREBASE_CHECK_REVOKED is off: the
    sensitive routes then verify without the check (never in production,
    `Settings` refuses it there)."""
    if not settings.firebase_check_revoked:
        return None
    from firebase_admin import credentials as firebase_credentials

    return firebase_credentials.ApplicationDefault()


def _skip_revocation_checks(settings: Settings) -> bool:
    """Development / test with FIREBASE_CHECK_REVOKED off: sensitive routes
    verify the token fully but skip the revocation lookup. Never in
    production (`Settings` and the provider constructor both refuse it)."""
    return not settings.firebase_check_revoked and settings.app_env != "production"


def _default_customer_identity_provider(settings: Settings, actor_provider: ActorProvider | None,
                                        auth_provider: AuthProvider | None) -> CustomerIdentityProvider | None:
    """Module 55E-1. `firebase`: verifies Firebase ID tokens (the emulator
    only outside production). `dev`: the Module 54 customer-account
    principal, which exists exactly when the dev actor principals do —
    never in production (`Settings` refuses `dev` there)."""
    if settings.customer_auth_provider == "firebase":
        return FirebaseCustomerIdentityProvider(settings.firebase_project_id or "",
                                                allow_emulator=settings.app_env != "production",
                                                expected_role=ROLE_CUSTOMER,
                                                accepted_kinds=settings.accepted_signin_kinds,
                                                revocation_credential=_revocation_credential(settings),
                                                skip_revocation_checks=_skip_revocation_checks(settings))
    if actor_provider is None:
        return None
    return DevCustomerIdentityProvider(actor_provider, auth_provider)


def production_evidence_readiness(settings: Settings, storage: EvidenceStorage | None,
                                  verifier: EvidenceVerifier) -> list[str]:
    """Phase 2.5B: what production still lacks for mandatory real evidence
    (U7). Empty means ready. Phase 2.9A: production refuses to start unless
    it is empty (`create_app`); `/ready` reports it too."""
    unmet = []
    if storage is None or not storage.is_real:
        unmet.append("no real evidence storage provider is configured (EVIDENCE_STORAGE_PROVIDER)")
    if not verifier.verifies_real_evidence:
        unmet.append("the evidence verifier cannot verify real evidence")
    if not settings.evidence_storage_required:
        unmet.append("EVIDENCE_STORAGE_REQUIRED is off")
    return unmet


def _cycle3_customer_routers(settings: Settings) -> list[Any]:
    """Instant Cycle 3 customer routers, by flag (docs/instant_cycle3_contract.md)."""
    from app.extra_work.router import customer_router as extra_work
    from app.jobroom.router import customer_router as job_room
    from app.wallet.router import customer_router as wallet
    from app.notifications.router import customer_router as notifications
    from app.otp.router import customer_router as otp

    return [r for flag, r in ((settings.instant_otp_enabled, otp),
                              (settings.instant_notifications_enabled, notifications),
                              (settings.instant_extra_work_enabled, extra_work),
                              (settings.instant_job_room_enabled, job_room),
                              (settings.instant_wallet_enabled, wallet)) if flag]


def _cycle3_worker_routers(settings: Settings) -> list[Any]:
    from app.extra_work.router import worker_router as extra_work
    from app.jobroom.router import worker_router as job_room
    from app.wallet.router import worker_router as wallet
    from app.notifications.router import worker_router as notifications
    from app.gates.router import partner_router as gates
    from app.kyc.router import router as kyc_uploads
    from app.onboarding.router import applicant_router as onboarding
    from app.otp.router import worker_router as otp

    return [r for flag, r in ((settings.instant_otp_enabled, otp),
                              (settings.instant_notifications_enabled, notifications),
                              (settings.instant_extra_work_enabled, extra_work),
                              (settings.instant_job_room_enabled, job_room),
                              (settings.instant_wallet_enabled, wallet),
                              (settings.instant_worker_onboarding_enabled, onboarding),
                              # T-M2b: E-02, E-10, E-11 and the KYC uploads (only with a store)
                              (settings.instant_worker_onboarding_enabled, gates),
                              (settings.instant_worker_onboarding_enabled and settings.kyc_storage_provider != "none",
                               kyc_uploads)) if flag]


def _cycle3_operations_routers(settings: Settings) -> list[Any]:
    """`/dev/operations/...` routers; re-mounted at `/operations/...` for staff."""
    from app.alerts.router import dev_operations_router as alerts
    from app.autodispatch.router import dev_operations_router as dispatch_attempts
    from app.extra_work.router import dev_operations_router as extra_work
    from app.onboarding.router import dev_operations_router as onboarding

    # Instant Cycle 4 (docs/instant_cycle4_contract.md), each absent while its flag is off.
    from app.activation.router import dev_operations_router as activation
    from app.alerts.router import board_router as alert_board
    from app.notifications.router import dev_operations_router as notifications
    from app.scheduler.router import dev_operations_router as scheduler

    return [r for flag, r in ((settings.instant_extra_work_enabled, extra_work),
                              (settings.instant_auto_dispatch_enabled, dispatch_attempts),
                              (settings.instant_worker_onboarding_enabled, onboarding),
                              (settings.instant_operations_alerts_enabled, alerts),
                              (settings.instant_notifications_enabled, notifications),
                              (settings.instant_worker_activation_enabled, activation),
                              (settings.instant_scheduler_enabled, scheduler),
                              (settings.instant_alert_acks_enabled, alert_board)) if flag]


def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    auth_provider: AuthProvider | None | object = _UNSET,
    actor_provider: ActorProvider | None | object = _UNSET,
    customer_identity_provider: CustomerIdentityProvider | None | object = _UNSET,
    worker_identity_provider: WorkerIdentityProvider | None | object = _UNSET,
    staff_verifier: EntraTokenVerifier | None | object = _UNSET,
    evidence_verifier: EvidenceVerifier | None = None,
    evidence_storage: EvidenceStorage | None = None,
    kyc_storage: Any = None,  # T-M2b: a KYC storage / encryptor test double (the settings still choose `local_dev`)
    kyc_encryptor: Any = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format, service="api", environment=settings.app_env,
                      deployment=settings.deployment_env)

    database = database or Database(settings.database_url)
    if auth_provider is _UNSET:
        # The unsigned dev worker token: dev auth only, never in production.
        auth_provider = DevTokenAuthProvider() if settings.dev_auth_active else None
    if worker_identity_provider is _UNSET:
        # Phase 2: production worker identity (Firebase Phone ID tokens).
        worker_identity_provider = (
            FirebaseWorkerIdentityProvider(settings.worker_firebase_project_id or "",
                                           allow_emulator=settings.app_env != "production",
                                           # R1-FU1: the Worker API's own setting
                                           accepted_kinds=settings.worker_accepted_signin_kinds,
                                           revocation_credential=_revocation_credential(settings),
                                           skip_revocation_checks=_skip_revocation_checks(settings))
            if settings.worker_auth_provider == "firebase" else None)
    if staff_verifier is _UNSET:
        # Phase 2: production Operations / Quality identity (Microsoft Entra ID).
        staff_verifier = (
            EntraTokenVerifier(settings.entra_tenant_id or "", settings.entra_api_audience or "",
                               settings.entra_required_scope or "")
            if settings.staff_auth_provider == "entra"
            # T-M1b: the dev-only loopback staff sign-in (Settings refuse it in production / off loopback).
            else LocalStaffVerifier() if settings.staff_auth_provider == "local"
            # T2-M2: Firebase staff with TOTP (and the test-only fallback against the local emulator, D8).
            else _firebase_staff_verifier(settings) if settings.staff_auth_provider == "firebase" else None)
    if actor_provider is _UNSET:
        # Customer/quality decisions have no production identity yet; the
        # dev-only principals exist only alongside dev auth.
        actor_provider = DevActorAuthProvider() if settings.dev_auth_active else None
    if customer_identity_provider is _UNSET:
        customer_identity_provider = _default_customer_identity_provider(
            settings, actor_provider, auth_provider)  # type: ignore[arg-type]
    if settings.app_env == "production" and customer_identity_provider is not None and getattr(
            customer_identity_provider, "name", None) != "firebase":
        # Defence in depth: only a verifying provider may serve production.
        raise RuntimeError("Only the Firebase customer identity provider may run when APP_ENV=production.")
    if settings.app_env == "production" and (auth_provider is not None or actor_provider is not None):
        # Phase 2, defence in depth: the unsigned dev worker / staff / customer
        # principals (and every /dev route they would mount) never run in production.
        raise RuntimeError("Development authentication providers may not run when APP_ENV=production.")
    if settings.app_env == "production" and worker_identity_provider is None:
        # Phase 2.9A: never start a production API whose worker routes can only answer 503.
        raise RuntimeError("A worker identity provider (WORKER_AUTH_PROVIDER=firebase) is required when "
                           "APP_ENV=production.")
    if settings.app_env == "production" and staff_verifier is None:
        # Phase 2.9A: never start a production API without its Operations / Quality routes.
        raise RuntimeError("A staff identity verifier (STAFF_AUTH_PROVIDER=entra or firebase) is required when "
                           "APP_ENV=production.")
    # Phase 2.5B/2.5C: evidence storage. EVIDENCE_STORAGE_PROVIDER=none (the
    # default) leaves it None; `azure_blob` builds the Azure adapter (no
    # network call at startup). Tests inject doubles, which are never
    # accepted in production.
    if evidence_storage is None and settings.evidence_storage_provider == "azure_blob":
        from app.evidence.azure_blob import build_azure_blob_storage

        evidence_storage = build_azure_blob_storage(settings)
    if evidence_storage is None and settings.evidence_storage_provider == "gcs":  # Stage 4: the production target
        from app.evidence.gcs import build_gcs_evidence_storage

        evidence_storage = build_gcs_evidence_storage(settings)
    if evidence_storage is None and settings.evidence_storage_provider == "local_dev":  # S1-T1 (I-7): never production
        from app.evidence.local_dev import LocalDevEvidenceStorage

        evidence_storage = LocalDevEvidenceStorage(settings.evidence_local_dir or "", settings.evidence_local_base_url)
    if settings.app_env == "production" and evidence_storage is not None and not evidence_storage.is_real:
        raise RuntimeError("Only a real evidence storage provider may run when APP_ENV=production.")
    if settings.evidence_storage_required and evidence_storage is None:
        raise RuntimeError("EVIDENCE_STORAGE_REQUIRED needs a configured evidence storage provider.")
    # Phase 2.4C (D3, U9) / 2.5B: without storage the default verifier verifies
    # nothing; with storage it verifies persisted uploads (and re-reads them).
    # Production must not offer the re-clean workflow until a verifier of real
    # evidence is configured.
    evidence_verifier = evidence_verifier or (
        PersistedEvidenceVerifier(evidence_storage) if evidence_storage is not None else NoEvidenceStore())
    if (settings.app_env == "production" and settings.re_clean_workflow_enabled
            and not evidence_verifier.verifies_real_evidence):
        raise RuntimeError("RE_CLEAN_WORKFLOW_ENABLED needs an evidence verifier of real evidence when "
                           "APP_ENV=production; none is configured.")
    if settings.app_env == "production":
        # Phase 2.9A (closes Phase 2.8E R1): the Phase 2.5B report is now a
        # startup refusal. Production never runs while placeholder evidence
        # could be accepted or a first visit could pass review without
        # verified photos.
        unmet = production_evidence_readiness(settings, evidence_storage, evidence_verifier)
        if unmet:
            raise RuntimeError("Production requires enforced real evidence; refusing to start: "
                               f"{'; '.join(unmet)}.")

    if settings.app_env == "production" and settings.instant_pricing_enabled and has_provisional_prices():
        # Instant contract v1, defence in depth (`Settings` refuses it first).
        raise RuntimeError("INSTANT_PRICING_ENABLED with PROVISIONAL placeholder prices may not run when "
                           "APP_ENV=production.")

    # M6: the customer service area. Off (default): never read, booking
    # unchanged. On: validated in full here; any problem refuses startup in
    # every environment (never accept-all).
    service_area = None
    if settings.service_area_enforcement_enabled:
        try:
            service_area = load_service_area(settings.service_area_config_path,
                                             production=settings.app_env == "production")
        except ServiceAreaConfigError as exc:
            raise RuntimeError(f"SERVICE_AREA_ENFORCEMENT_ENABLED: invalid service-area configuration: {exc}.") \
                from None
        logger.info("Service area enforced: %s, %d enabled pincode(s).", service_area.city,
                    len(service_area.enabled))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if not database.is_reachable():
            logger.warning("Starting without database connectivity; /health and /ready will report it.")
        if auth_provider is None and worker_identity_provider is None:
            logger.warning("No worker authentication configured; worker routes return 503.")
        yield
        database.dispose()

    # M9a: no interactive docs or public schema in production
    # (`Settings.api_docs_served`); `app.openapi()` still works in-process.
    docs = settings.api_docs_served
    app = FastAPI(title="ECOHOMELY API", version="0.1.0", lifespan=lifespan,
                  docs_url="/docs" if docs else None, redoc_url="/redoc" if docs else None,
                  openapi_url="/openapi.json" if docs else None)
    app.state.settings = settings
    # Instant Cycle 6 WS3 (O-WS3-7): the unhandled-500 handler sets HSTS itself
    # (that response bypasses every middleware); None when HSTS is off.
    app.state.hsts_header = (f"max-age={settings.hsts_max_age_seconds}"
                             if settings.hsts_max_age_seconds > 0 else None)
    if settings.hsts_max_age_seconds > 0:
        # M9a: HSTS on every response (errors included), when configured.
        hsts = f"max-age={settings.hsts_max_age_seconds}"

        @app.middleware("http")
        async def _strict_transport_security(request: Request, call_next: Any) -> Response:
            response: Response = await call_next(request)
            response.headers.setdefault("Strict-Transport-Security", hsts)
            return response
    if settings.cors_origins:
        # Exact allowlist only (never "*"), no cookies: staff send bearer tokens.
        # Instant Cycle 6 WS3: clients may send X-Request-ID, and browsers may read it.
        app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=False,
                           allow_methods=["GET", "POST", "PUT", "DELETE"],
                           allow_headers=["Authorization", "Content-Type", "Idempotency-Key", REQUEST_ID_HEADER],
                           expose_headers=[REQUEST_ID_HEADER], max_age=600)
    # Instant Cycle 6 WS3: added LAST, so it is the outermost user middleware —
    # every response (CORS preflights, HSTS, handled errors) carries
    # X-Request-ID; the unhandled-500 handler sets it itself. In JSON mode it
    # also writes the access line that replaces Uvicorn's (O-WS3-3).
    app.add_middleware(RequestIdMiddleware, access_log=settings.log_format == "json")
    app.state.database = database
    app.state.auth_provider = auth_provider
    app.state.actor_provider = actor_provider
    app.state.customer_identity_provider = customer_identity_provider
    app.state.worker_identity_provider = worker_identity_provider
    app.state.staff_verifier = staff_verifier
    app.state.evidence_verifier = evidence_verifier
    app.state.evidence_storage = evidence_storage
    if settings.evidence_storage_provider == "local_dev" and settings.app_env != "production":
        from app.evidence.dev_store_router import router as dev_evidence_store  # S1-T1: signed PUT/GET, loopback only

        app.include_router(dev_evidence_store)
    # T-M2b (E-04): the KYC store; only the local development adapter exists (Settings refuse it in production).
    app.state.kyc_storage, app.state.kyc_encryptor = None, None
    if settings.kyc_storage_provider == "local_dev":
        from app.kyc.storage import LocalDevKycStorage, NoEncryption

        app.state.kyc_storage = kyc_storage if kyc_storage is not None else LocalDevKycStorage(settings.kyc_local_dir or "")
        app.state.kyc_encryptor = kyc_encryptor if kyc_encryptor is not None else NoEncryption()
    elif settings.kyc_storage_provider == "gcs":  # Stage 4; Settings refuse any KYC store in production (no encryptor yet)
        from app.kyc.gcs import build_gcs_kyc_storage
        from app.kyc.storage import NoEncryption

        app.state.kyc_storage = kyc_storage if kyc_storage is not None else build_gcs_kyc_storage(settings)
        app.state.kyc_encryptor = kyc_encryptor if kyc_encryptor is not None else NoEncryption()
    if settings.kyc_storage_provider != "none":
        import secrets

        from app.customers import photo_urls

        photo_urls.SIGNER.update(key=secrets.token_bytes(32), ttl=300)  # E-56: signed photo URLs, 300 s, per process
    else:
        from app.customers import photo_urls

        photo_urls.SIGNER.clear()  # no store: no photo URL exists
    app.state.evidence_limits = EvidenceLimits.from_settings(settings)
    app.state.service_area = service_area  # M6: None while enforcement is off
    # Instant Cycle 2: the payment provider exists only while payments are on
    # (the mock is never built for production: `build_payment_provider`).
    payment_provider = build_payment_provider(settings) if settings.instant_payments_enabled else None
    app.state.payment_provider = payment_provider
    if payment_provider is not None:
        CHECKOUT_KEY_IDS[payment_provider.name] = payment_provider.key_id
    app.state.schema_heads = migration_heads()  # Phase 2.9A: `/ready` compares the database with these

    register_error_handlers(app)
    app.include_router(health_router)
    app.include_router(api_router)
    app.include_router(evidence_worker_router, prefix=API_V1_PREFIX)  # Phase 2.5B
    from app.tracking.router import public_router as tracking_public_router, worker_router as tracking_worker_router

    app.include_router(tracking_worker_router, prefix=API_V1_PREFIX)  # T-M2b E-61: locations only while en_route
    app.include_router(tracking_public_router)  # T-M2b E-64: GET /share/{token} (public, token-authorised)
    if settings.test_clock_enabled:  # T-I: the E2E proof only (Settings refuse it in production)
        from app.dev.test_clock import router as test_clock_router

        app.include_router(test_clock_router, prefix=API_V1_PREFIX)
    from app.ratings.router import worker_router as ratings_worker_router

    app.include_router(ratings_worker_router, prefix=API_V1_PREFIX)  # T-M3 E-90b: the partner rates the customer
    from app.support.router import worker_router as support_worker_router

    app.include_router(support_worker_router, prefix=API_V1_PREFIX)  # T-I E-124: the partner's own tickets
    if actor_provider is not None:
        app.include_router(dev_decisions_router, prefix=API_V1_PREFIX)
        app.include_router(dev_dispatch_router, prefix=API_V1_PREFIX)
        app.include_router(dev_operations_router, prefix=API_V1_PREFIX)
        app.include_router(dev_eligibility_router, prefix=API_V1_PREFIX)
        app.include_router(dev_training_router, prefix=API_V1_PREFIX)
        app.include_router(dev_territories_router, prefix=API_V1_PREFIX)
        app.include_router(dev_schedule_router, prefix=API_V1_PREFIX)
        app.include_router(dev_jobs_router, prefix=API_V1_PREFIX)
        app.include_router(dev_dispatch_context_router, prefix=API_V1_PREFIX)
        app.include_router(dev_offers_router, prefix=API_V1_PREFIX)
        app.include_router(dev_customer_intake_router, prefix=API_V1_PREFIX)  # Module 54
        app.include_router(dev_intake_operations_router, prefix=API_V1_PREFIX)  # Module 54
        app.include_router(dev_worker_identity_router, prefix=API_V1_PREFIX)  # Phase 2
        app.include_router(dev_quality_router, prefix=API_V1_PREFIX)  # Phase 2.1 (reads)
        app.include_router(dev_staff_router, prefix=API_V1_PREFIX)  # Phase 2.1
        app.include_router(dev_quality_issues_router, prefix=API_V1_PREFIX)  # Phase 2.4C (read)
        app.include_router(dev_evidence_quality_router, prefix=API_V1_PREFIX)  # Phase 2.5B
        app.include_router(dev_evidence_operations_router, prefix=API_V1_PREFIX)  # Phase 2.5B
        app.include_router(dev_incident_operations_router, prefix=API_V1_PREFIX)  # Phase 2.8C
        app.include_router(dev_scope_change_operations_router, prefix=API_V1_PREFIX)  # Phase 2.8D
        if settings.re_clean_workflow_enabled:
            app.include_router(dev_re_clean_router, prefix=API_V1_PREFIX)  # Phase 2.4C
        if settings.instant_payments_enabled:
            app.include_router(dev_payment_operations_router, prefix=API_V1_PREFIX)  # Cycle 2
        if settings.instant_cancellation_enabled:
            app.include_router(dev_cancellation_operations_router, prefix=API_V1_PREFIX)  # Cycle 2
        for router in _cycle3_operations_routers(settings):
            app.include_router(router, prefix=API_V1_PREFIX)  # Cycle 3
    # Instant Cycle 3 worker-side routes (each absent — 404 — while its flag is off).
    for router in _cycle3_worker_routers(settings):
        app.include_router(router, prefix=API_V1_PREFIX)
    if staff_verifier is not None:
        # Phase 2: the production Operations / Quality API — the same handlers,
        # Microsoft Entra ID staff with explicit role grants only.
        app.include_router(production_router(re_clean_enabled=settings.re_clean_workflow_enabled,
                                             payments_enabled=settings.instant_payments_enabled,
                                             cancellation_enabled=settings.instant_cancellation_enabled,
                                             cycle3=_cycle3_operations_routers(settings),
                                             gates_enforced=settings.instant_gates_enforced),
                           prefix=API_V1_PREFIX)
    if staff_verifier is not None and settings.instant_wallet_enabled:
        from app.wallet.router import staff_router as wallet_staff

        app.include_router(wallet_staff, prefix=API_V1_PREFIX)
    if staff_verifier is not None and settings.instant_job_room_enabled:
        from app.jobroom.router import staff_router as job_room_staff

        app.include_router(job_room_staff, prefix=API_V1_PREFIX)
    if isinstance(staff_verifier, LocalStaffVerifier):
        from app.staff.local_login import router as local_staff_login_router

        app.include_router(local_staff_login_router, prefix=API_V1_PREFIX)  # T-M1b: POST /dev/staff/login
    if getattr(staff_verifier, "totp_fallback", None) is not None:
        if settings.app_env == "production":  # T2-M3 (handover 10G): never, whatever was injected
            raise RuntimeError("The test-only staff TOTP fallback may not run when APP_ENV=production.")
        from app.staff.totp_route import router as staff_totp_router

        app.include_router(staff_totp_router, prefix=API_V1_PREFIX)  # T2-M2: POST /dev/staff/totp-session (D8)
    if staff_verifier is not None:
        _mount_t2_staff_administration(app)  # T2-M3: E-126 audit read, department-head proposals
    if settings.instant_payouts_enabled:
        _mount_t2_payouts(app, staff=staff_verifier is not None)  # T2-M4: E-111..E-117
    if settings.instant_sos_enabled:
        _mount_t2_sos(app, customers=customer_identity_provider is not None, staff=staff_verifier is not None)  # T2-M5
    # T-M1a: the public pincode check (E-30); the staff routes are in the production router.
    app.include_router(service_area_public_router, prefix=API_V1_PREFIX)
    if customer_identity_provider is not None:
        app.include_router(service_area_customer_router, prefix=API_V1_PREFIX)  # E-31
        # Module 55B-D: the Customer App namespace, mounted whenever a customer
        # identity provider exists (Module 55E-1) — Firebase in production,
        # the dev customer-account principal in development/test. The
        # `/dev/...` routes above stay dev-only.
        app.include_router(customer_router, prefix=API_V1_PREFIX)
        if settings.kyc_storage_provider != "none":
            from app.customers.photo_router import router as professional_photo_router

            app.include_router(professional_photo_router, prefix=API_V1_PREFIX)  # T-M2b E-56: signed photo URL
        from app.tracking.router import customer_router as tracking_customer_router

        app.include_router(tracking_customer_router, prefix=API_V1_PREFIX)  # T-M2b E-62, E-63
        from app.ratings.router import customer_router as ratings_customer_router

        app.include_router(ratings_customer_router, prefix=API_V1_PREFIX)  # T-M3 E-90a: the customer rates the partner
        from app.support.router import customer_router as support_customer_router

        app.include_router(support_customer_router, prefix=API_V1_PREFIX)  # T-I E-124: the customer's own tickets
        from app.instant_settings.router import customer_router as instant_offers_router

        app.include_router(instant_offers_router, prefix=API_V1_PREFIX)
        if settings.instant_pricing_enabled:
            # Instant contract v1: `GET /customer/quote`; absent (404) while off.
            app.include_router(customer_pricing_router, prefix=API_V1_PREFIX)
        if settings.instant_payments_enabled:
            app.include_router(customer_payment_router, prefix=API_V1_PREFIX)  # Cycle 2
        if settings.instant_cancellation_enabled:
            app.include_router(customer_cancellation_router, prefix=API_V1_PREFIX)  # Cycle 2
        for router in _cycle3_customer_routers(settings):
            app.include_router(router, prefix=API_V1_PREFIX)  # Cycle 3
    if settings.instant_payments_enabled:
        # Cycle 2: signature-authenticated provider webhook (no bearer token).
        app.include_router(payment_webhook_router, prefix=API_V1_PREFIX)
    _mount_consent(app, settings, customer_identity_provider is not None)  # T2-M1: E-130, E-131
    from app.teams.mount import mount as _mount_teams_billing

    _mount_teams_billing(app, settings, staff=staff_verifier is not None)  # S1-T3: E-141..E-149 (each behind its flag)
    return app


def _firebase_staff_verifier(settings: Settings) -> Any:
    """T2-M2 (Session T2): the Firebase staff verifier; the test-only TOTP fallback only when Settings allowed it
    (development/test, a demo-* project, the emulator on loopback). T2-M3: revocation checks with Application Default
    Credentials when STAFF_FIREBASE_CHECK_REVOKED (required in production; loaded lazily, nothing is read at start-up);
    with Microsoft Entra configured too, Entra stays accepted for Instant Ops (handover 10G)."""
    from app.auth.firebase_staff import FirebaseAndEntraStaffVerifier, FirebaseStaffVerifier
    from app.staff.totp_fallback import TotpFallback

    allow_emulator = settings.app_env != "production"
    fallback = TotpFallback() if settings.staff_totp_fallback_enabled and allow_emulator else None
    revocation_credential = None
    if settings.staff_firebase_check_revoked or settings.app_env == "production":  # G1: always on in production
        from firebase_admin import credentials as firebase_credentials

        revocation_credential = firebase_credentials.ApplicationDefault()
    firebase = FirebaseStaffVerifier(settings.staff_firebase_project_id or "", allow_emulator=allow_emulator,
                                     totp_fallback=fallback, revocation_credential=revocation_credential,
                                     password_only=settings.staff_password_only_enabled)
    entra = (settings.entra_tenant_id or "").strip(), (settings.entra_api_audience or "").strip(), \
        (settings.entra_required_scope or "").strip()
    if settings.staff_entra_enabled and all(entra):  # IAM-STF-007 (T2-90): STAFF_ENTRA_ENABLED=false -> Firebase only
        return FirebaseAndEntraStaffVerifier(firebase, EntraTokenVerifier(*entra))
    return firebase


def _mount_t2_staff_administration(app: FastAPI) -> None:
    """T2-M3 (Session T2): `GET /operations/audit-events` (E-126) and the two-person department-head proposals
    (`/operations/staff/...`). Staff realm only (the `/operations/` prefix); mounted with a staff verifier."""
    from app.audit.router import router as audit_router
    from app.staff.head_router import router as head_router

    app.include_router(audit_router, prefix=API_V1_PREFIX)
    from app.instant_settings.router import staff_router as instant_settings_router

    app.include_router(instant_settings_router, prefix=API_V1_PREFIX)
    app.include_router(head_router, prefix=API_V1_PREFIX)
    from app.consent.erasure_router import router as erasure_router  # G4 (10I): two-person consent erasure

    app.include_router(erasure_router, prefix=API_V1_PREFIX)


def _mount_t2_payouts(app: FastAPI, *, staff: bool) -> None:
    """T2-M4 (Session T2): the partner's earnings and payouts (E-111, E-112) and, with a staff verifier, the finance
    routes (E-114..E-117). Only with INSTANT_PAYOUTS_ENABLED (refused in production while the fees are provisional)."""
    from app.payouts.router import operations_router as payouts_operations_router
    from app.payouts.router import worker_router as payouts_worker_router

    app.include_router(payouts_worker_router, prefix=API_V1_PREFIX)
    if staff:
        app.include_router(payouts_operations_router, prefix=API_V1_PREFIX)


def _mount_t2_sos(app: FastAPI, *, customers: bool, staff: bool) -> None:
    """T2-M5 (Session T2): E-100 (with the customer namespace), E-101, and with a staff verifier E-103 / E-105. Only with
    INSTANT_SOS_ENABLED (refused in production: mock SMS only)."""
    from app.sos.router import customer_router as sos_customer_router
    from app.sos.router import operations_router as sos_operations_router
    from app.sos.router import worker_router as sos_worker_router

    if customers:
        app.include_router(sos_customer_router, prefix=API_V1_PREFIX)
    app.include_router(sos_worker_router, prefix=API_V1_PREFIX)
    if staff:
        app.include_router(sos_operations_router, prefix=API_V1_PREFIX)


def _mount_consent(app: FastAPI, settings: Settings, customers: bool) -> None:
    """T2-M1 (Session T2): the consent ledger routes. E-131 with the customer namespace; E-130 only with a
    configured internal service realm (INTERNAL_SERVICE_AUTH_PROVIDER)."""
    from app.consent import waitlist as _waitlist_listener  # noqa: F401 - waitlist consent -> ledger listener
    from app.consent.router import customer_router as consent_customer_router
    from app.consent.router import internal_router as consent_internal_router
    from app.consent.service_auth import build_internal_service_verifier

    app.state.internal_service_verifier = build_internal_service_verifier(settings)
    if customers:
        app.include_router(consent_customer_router, prefix=API_V1_PREFIX)
    if app.state.internal_service_verifier is not None:
        app.include_router(consent_internal_router, prefix=API_V1_PREFIX)
