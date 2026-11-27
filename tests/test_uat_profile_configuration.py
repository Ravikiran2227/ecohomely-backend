"""Safe UAT profile contract: Firebase development identity plus mock providers.

No network, Railway database or provider is contacted here.  The test guards
the values represented by ``railway.uat.env.example`` so a future change cannot
quietly turn the UAT profile back into unsigned development identity or a live
payment/provider profile.
"""

from tests.conftest import make_settings


def test_uat_safe_profile_accepts_development_firebase_and_mock_instant_flow() -> None:
    settings = make_settings(
        app_env="development",
        deployment_env="development",
        api_host="0.0.0.0",
        customer_auth_provider="firebase",
        firebase_project_id="ecohomely-dev-4e198",
        firebase_accepted_signin_kinds="custom",
        worker_auth_provider="firebase",
        worker_firebase_project_id="ecohomely-dev-4e198",
        worker_firebase_accepted_signin_kinds="custom",
        staff_auth_provider="firebase",
        staff_firebase_project_id="ecohomely-dev-4e198",
        staff_totp_fallback_enabled=False,
        payment_provider="mock",
        bathroom_cleaning_customer_enabled=True,
        instant_pricing_enabled=True,
        instant_payments_enabled=True,
        instant_cancellation_enabled=True,
        instant_notifications_enabled=True,
        notification_provider="mock",
        instant_auto_dispatch_enabled=True,
        instant_scheduler_enabled=True,
        instant_otp_enabled=False,
        instant_payouts_enabled=False,
        subscription_trial_enabled=False,
        evidence_storage_provider="none",
        kyc_storage_provider="none",
    )

    assert settings.firebase_project_id == "ecohomely-dev-4e198"
    assert settings.worker_firebase_project_id == "ecohomely-dev-4e198"
    assert settings.staff_firebase_project_id == "ecohomely-dev-4e198"
    assert settings.customer_auth_provider == settings.worker_auth_provider == "firebase"
    assert settings.payment_provider == settings.notification_provider == "mock"
    assert settings.instant_payments_enabled and settings.instant_pricing_enabled
    assert not settings.instant_otp_enabled
    assert not settings.instant_payouts_enabled
    assert not settings.subscription_trial_enabled
