"""S1-T3 / S1-T4: mounts the Team, subscription billing and ToLet routes (one call from `app.main.create_app`).

- ToLet (S1-T4): while TOLET_ENABLED; customer routes with a payment provider and the customer sign-in, service routes
  with INTERNAL_SERVICE_AUTH_PROVIDER, staff routes with a staff verifier.

- Team routes: while INSTANT_TEAMS_ENABLED and partner onboarding is on (the applicant sign-in); staff routes only with a
  staff verifier (the `/operations/` prefix puts them in the staff realm).
- Billing routes: while SUBSCRIPTION_BILLING_ENABLED and a payment provider is configured (else absent: 404)."""

from typing import Any


def mount(app: Any, settings: Any, *, staff: bool) -> None:
    from app.api.v1.router import API_V1_PREFIX

    if settings.instant_teams_enabled and settings.instant_worker_onboarding_enabled:
        from app.teams.router import partner_router, staff_router

        app.include_router(partner_router, prefix=API_V1_PREFIX)
        if staff:
            app.include_router(staff_router, prefix=API_V1_PREFIX)
    if (settings.subscription_billing_enabled and settings.instant_worker_onboarding_enabled
            and getattr(app.state, "payment_provider", None) is not None):
        from app.subscriptions.router import partner_router as billing_partner
        from app.subscriptions.router import staff_router as billing_staff

        app.include_router(billing_partner, prefix=API_V1_PREFIX)
        if staff:
            app.include_router(billing_staff, prefix=API_V1_PREFIX)
    if settings.tolet_enabled:  # S1-T4: E-150..E-156 and the ToLet outbox
        from app.tolet.router import customer_router as tolet_customer
        from app.tolet.router import internal_router as tolet_internal
        from app.tolet.router import staff_router as tolet_staff

        payments = getattr(app.state, "payment_provider", None) is not None
        if payments and getattr(app.state, "customer_identity_provider", None) is not None:
            app.include_router(tolet_customer, prefix=API_V1_PREFIX)
        if getattr(app.state, "internal_service_verifier", None) is not None:
            app.include_router(tolet_internal, prefix=API_V1_PREFIX)  # orders need the provider: 503 without one
        if staff:
            app.include_router(tolet_staff, prefix=API_V1_PREFIX)
    if settings.regular_online_payment_enabled and getattr(app.state, "payment_provider", None) is not None:
        from app.regular_pay.router import customer_router as regular_pay_customer  # FIN-PAY-006: E-381a/b, C8 pull
        from app.regular_pay.router import internal_router as regular_pay_internal
        from app.regular_pay.router import staff_router as regular_pay_staff

        if getattr(app.state, "customer_identity_provider", None) is not None:
            app.include_router(regular_pay_customer, prefix=API_V1_PREFIX)
        if getattr(app.state, "internal_service_verifier", None) is not None:
            app.include_router(regular_pay_internal, prefix=API_V1_PREFIX)
        if staff:
            app.include_router(regular_pay_staff, prefix=API_V1_PREFIX)
    if settings.customer_subscriptions_enabled and getattr(app.state, "payment_provider", None) is not None:
        from app.amc.router import customer_router as amc_customer  # CUS-SUB-001: E-380a..e (pay per visit)
        from app.amc.router import staff_router as amc_staff

        if getattr(app.state, "customer_identity_provider", None) is not None:
            app.include_router(amc_customer, prefix=API_V1_PREFIX)
        if staff:
            app.include_router(amc_staff, prefix=API_V1_PREFIX)
    if settings.marketing_enabled and staff:  # handover 10N, contract 17.5/17.6: agency register, Social Media tile
        from app.marketing.agencies import router as agencies_router
        from app.marketing.campaigns import router as campaigns_router  # contract 17.1

        app.include_router(agencies_router, prefix=API_V1_PREFIX)
        app.include_router(campaigns_router, prefix=API_V1_PREFIX)
        from app.marketing.d13 import router as d13_router  # handover v1.32 10P: D13 calendar and leads

        app.include_router(d13_router, prefix=API_V1_PREFIX)
    if settings.marketing_enabled and settings.coupons_enabled:  # contract 17.2: E-360..E-364
        from app.marketing.coupons import customer_router as coupons_customer
        from app.marketing.coupons import router as coupons_router

        if staff:
            app.include_router(coupons_router, prefix=API_V1_PREFIX)
        if getattr(app.state, "customer_identity_provider", None) is not None:
            app.include_router(coupons_customer, prefix=API_V1_PREFIX)
            if settings.referrals_enabled:  # contract 17.3: E-365
                from app.marketing.referrals import customer_router as referrals_customer

                app.include_router(referrals_customer, prefix=API_V1_PREFIX)
    if settings.communication_hub_enabled:  # handover v1.32 10P: D14 inbox, chat oversight, reports/blocks
        from app.communication.router import internal_router as chat_internal
        from app.communication.router import router as communication_router

        if staff:
            app.include_router(communication_router, prefix=API_V1_PREFIX)
        if getattr(app.state, "internal_service_verifier", None) is not None:
            app.include_router(chat_internal, prefix=API_V1_PREFIX)
    if settings.dynamic_content_enabled:  # handover v1.32 10P item 4: content items, public slot reads, counters
        from app.content.router import public_router as content_public
        from app.content.router import router as content_router

        if staff:
            app.include_router(content_router, prefix=API_V1_PREFIX)
        app.include_router(content_public, prefix=API_V1_PREFIX)
    if settings.reconciliation_enabled and staff:  # S1-T5: E-157..E-159
        from app.reconciliation.router import router as reconciliation_router
        from app.reconciliation.service import build_source

        if getattr(app.state, "reconciliation_source", None) is None:
            app.state.reconciliation_source = build_source(settings)
        app.include_router(reconciliation_router, prefix=API_V1_PREFIX)
    if staff:  # S1-T6: E-165/E-166 reveals and the console staff tools (CR-B-F1-1, 4, 7, 12, 14, 15); staff realm only
        from app.stafftools.reveals import router as reveals_router
        from app.stafftools.router import router as stafftools_router

        app.include_router(reveals_router, prefix=API_V1_PREFIX)
        app.include_router(stafftools_router, prefix=API_V1_PREFIX)
        from app.stafftools.queues import router as queues_router  # console list: E-57 board, CR-B5 reviews

        app.include_router(queues_router, prefix=API_V1_PREFIX)
        from app.stafftools.records import router as records_router  # console: audit trail of one record (T-141)

        app.include_router(records_router, prefix=API_V1_PREFIX)
        from app.workspace.router import router as workspace_router  # C1 T1: department workspaces

        app.include_router(workspace_router, prefix=API_V1_PREFIX)
        from app.workspace.people import router as people_router  # C1 T3: parity reads (PM-06/07/10/11/15/27)

        app.include_router(people_router, prefix=API_V1_PREFIX)
        from app.workspace.parity_b import router as parity_b_router  # C1 T3: PM-01/14/20/25

        app.include_router(parity_b_router, prefix=API_V1_PREFIX)
        from app.workspace.admin_b2 import router as admin_b2_router  # C1 T3: PM-03 staff admin, PM-26 exports

        app.include_router(admin_b2_router, prefix=API_V1_PREFIX)
    from app.workspace.parity_b import public_router as app_config_router  # PM-20/25: public app reads, no sign-in

    app.include_router(app_config_router, prefix=API_V1_PREFIX)
    if settings.regular_read_model_enabled and getattr(app.state, "internal_service_verifier", None) is not None:
        from app.regular_rm.router import router as regular_rm_router  # ANL-RM-001: service realm only

        app.include_router(regular_rm_router, prefix=API_V1_PREFIX)
    if settings.kpi_reports_enabled and staff:  # S1-T5: E-160..E-164 and the console reads (CR-B-F1-3, 9, 10)
        from app.reconciliation.kpis import router as kpi_router
        from app.reconciliation.reports import router as reports_router

        app.include_router(kpi_router, prefix=API_V1_PREFIX)
        app.include_router(reports_router, prefix=API_V1_PREFIX)
