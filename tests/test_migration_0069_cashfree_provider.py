"""Migration 0069: `payments` and `payment_webhook_events` accept the `cashfree` provider, on a temporary SQLite file and
the disposable PostgreSQL. Other providers stay refused; downgrade is refused while Cashfree rows exist."""

import pytest
from alembic import command
from sqlalchemy import create_engine

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0029_payment_kinds import REFUSED, T, _exec, _scalar, _seed_job

PREVIOUS = "0068_instant_profile"
HEAD = "0069_cashfree_provider"


def _payment(url: str, provider: str) -> None:
    _exec(url, "INSERT INTO payments (id, job_id, provider, provider_order_id, receipt, amount_minor, currency, status, "
               f"refunded_minor, expires_at, created_at, updated_at) VALUES ('pay-1', 'job-1', '{provider}', "
               f"'order-1', 'rcpt-1', 5000, 'INR', 'created', 0, {T}, {T}, {T})")


def _event(url: str, provider: str) -> None:
    _exec(url, "INSERT INTO payment_webhook_events (provider, provider_event_id, event_type, outcome, received_at) "
               f"VALUES ('{provider}', 'event-{provider}', 'PAYMENT_SUCCESS', 'processed', {T})")


def test_cashfree_is_refused_before_and_accepted_after(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _seed_job(create_engine(url))
    with pytest.raises(REFUSED):
        _payment(url, "cashfree")
    with pytest.raises(REFUSED):
        _event(url, "cashfree")
    command.upgrade(config, HEAD)
    _payment(url, "cashfree")
    _event(url, "cashfree")
    with pytest.raises(REFUSED):
        _event(url, "other")


def test_downgrade_is_refused_with_cashfree_rows_and_restores_0068_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _event(url, "cashfree")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0069"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM payment_webhook_events")
    command.downgrade(config, PREVIOUS)
    with pytest.raises(REFUSED):
        _event(url, "cashfree")
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_the_models_allow_the_same_providers() -> None:
    from app.payments.models import Payment, PaymentWebhookEvent

    for model in (Payment, PaymentWebhookEvent):
        rules = [str(c.sqltext) for c in model.__table__.constraints if str(c.name or "").endswith("provider_valid")]
        assert rules == ["provider IN ('mock', 'razorpay', 'cashfree')"]
