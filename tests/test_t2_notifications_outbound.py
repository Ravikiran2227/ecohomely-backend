"""T2-M1: contract section 5 notifications with mock providers and the consent rule (COM-CNS-001).

Transactional messages are queued and delivered (`simulated` under the mocks); non-transactional ones only with a
current opt-in, checked when queued and again when delivered (fail closed: `suppressed`, never sent, not in the
in-app feed). SMS (staff alerts, SOS, emergency contact) goes through the mock SMS provider, which records only the
last 4 digits; with a real push provider (production) there is no SMS provider yet and SMS rows fail. SQLite."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

import app.db.models  # noqa: F401
from app.consent import service as consent
from app.consent.models import ConsentSource, SubjectType
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.notifications import outbound
from app.notifications.delivery import deliver_one, due
from app.notifications.models import (
    Channel, DeliveryStatus, Notification, NotificationCategory as C, NotificationDelivery, OwnerType, Platform,
    RecipientType as R,
)
from app.notifications.provider import MockPushProvider, PushResult
from app.notifications.service import feed, register_device
from app.notifications.sms import MockSmsProvider

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
PHONE = "+919800005678"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'outbound.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        register_device(session, OwnerType.CUSTOMER, "cust-1", "device-token-cust-1", Platform.ANDROID, NOW)
        register_device(session, OwnerType.WORKER, "w-1001", "device-token-w-1001", Platform.ANDROID, NOW)
    yield db
    db.dispose()


def queue(database: Database, **kwargs: object) -> str:
    with database.session_factory() as session, session.begin():
        values = {"title": "Title", "body": "Body", "now": NOW, **kwargs}
        return outbound.send(session, **values).id  # type: ignore[arg-type]


def opt(database: Database, subject_type: SubjectType, subject_id: str, channel: str, purpose: str,
        opt_in: bool) -> None:
    with database.session_factory() as session, session.begin():
        consent.record(session, subject_type=subject_type, subject_id=subject_id, channel=channel, purpose=purpose,
                       opt_in=opt_in, text_version=f"v-{opt_in}", source=ConsentSource.APP,
                       recorded_by="test", now=NOW)


def deliver(database: Database, notification_id: str, push: object = None, sms: MockSmsProvider | None = None,
            now: datetime = NOW) -> str:
    with database.session_factory() as session, session.begin():
        return deliver_one(session, notification_id, push or MockPushProvider(), now, sms)  # type: ignore[arg-type]


def row(database: Database, notification_id: str) -> Notification:
    with database.session_factory() as session:
        found = session.get(Notification, notification_id)
        assert found is not None
        return found


def test_transactional_push_is_queued_and_simulated(database: Database) -> None:
    for category in (C.PAYMENT_RECEIVED, C.BALANCE_DUE, C.REFUND_PROCESSED, C.PARTNER_ASSIGNED, C.PARTNER_ARRIVED,
                     C.JOB_COMPLETED, C.TICKET_REPLY):
        nid = queue(database, recipient_type=R.CUSTOMER, recipient_id="cust-1", category=category)
        assert row(database, nid).delivery_status == "pending" and row(database, nid).channel == "push"
        push = MockPushProvider()
        assert deliver(database, nid, push) == "simulated" and len(push.sent) == 1
    for category in (C.KYC_DECISION, C.TRAINING_ASSIGNED, C.ASSESSMENT_RESULT, C.INSTANT_ACTIVATED, C.TRIAL_ENDING,
                     C.TRIAL_EXPIRED, C.PAYOUT_PAID):
        nid = queue(database, recipient_type=R.WORKER, recipient_id="w-1001", category=category)
        assert deliver(database, nid) == "simulated"


@pytest.mark.parametrize("category,purpose", [(C.AREA_OPENED, "service_availability"),
                                              (C.RATING_REQUEST, "service_feedback")])
def test_non_transactional_push_needs_a_current_opt_in(database: Database, category: C, purpose: str) -> None:
    refused = queue(database, recipient_type=R.CUSTOMER, recipient_id="cust-1", category=category)
    assert (row(database, refused).delivery_status, row(database, refused).last_error) == ("suppressed", "consent_missing")
    assert refused not in due_ids(database)  # never picked up for delivery
    assert deliver(database, refused) == "skipped"

    opt(database, SubjectType.CUSTOMER, "cust-1", "sms", purpose, True)  # another channel does not count
    other_channel = queue(database, recipient_type=R.CUSTOMER, recipient_id="cust-1", category=category)
    assert row(database, other_channel).delivery_status == "suppressed"

    opt(database, SubjectType.CUSTOMER, "cust-1", "push", purpose, True)
    allowed = queue(database, recipient_type=R.CUSTOMER, recipient_id="cust-1", category=category)
    assert row(database, allowed).delivery_status == "pending"
    assert deliver(database, allowed) == "simulated"

    withdrawn = queue(database, recipient_type=R.CUSTOMER, recipient_id="cust-1", category=category)
    opt(database, SubjectType.CUSTOMER, "cust-1", "push", purpose, False)  # withdrawn before delivery: wins
    push = MockPushProvider()
    assert deliver(database, withdrawn, push) == "suppressed" and push.sent == []
    assert row(database, withdrawn).last_error == "consent_missing"
    with database.session_factory() as session:
        shown = {n.id for n in feed(session, OwnerType.CUSTOMER, "cust-1", 50, 0)[0]}
    assert allowed in shown and not {refused, other_channel, withdrawn} & shown


def due_ids(database: Database) -> list[str]:
    with database.session_factory() as session:
        return due(session, 100, NOW + timedelta(hours=1))


def test_a_consent_check_error_suppresses(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    opt(database, SubjectType.CUSTOMER, "cust-1", "push", "service_availability", True)

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(consent, "latest", broken)
    nid = queue(database, recipient_type=R.CUSTOMER, recipient_id="cust-1", category=C.AREA_OPENED)
    assert row(database, nid).delivery_status == "suppressed"


def test_staff_sms_alert_through_the_mock_records_only_the_last_four_digits(database: Database) -> None:
    for category in (C.SOS_ALERT, C.STUCK_JOB, C.ESCALATION):
        nid = queue(database, recipient_type=R.STAFF, recipient_id="stf-oc1", category=category, channel=Channel.SMS,
                    phone_e164=PHONE)
        stored = row(database, nid)
        assert (stored.channel, stored.recipient_last4, stored.delivery_status) == ("sms", "5678", "pending")
        assert PHONE not in repr(stored.__dict__) and "980000" not in str(stored.data)
        sms = MockSmsProvider()
        assert deliver(database, nid, sms=sms) == "simulated"
        assert sms.sent == [("5678", category.value)]
        done = row(database, nid)
        assert (done.delivery_provider, done.delivery_attempts, done.delivered_at is not None) == ("mock_sms", 1, True)
    with database.session_factory() as session:
        assert list(session.scalars(select(NotificationDelivery))) == []  # SMS has no device rows


def test_sms_uses_the_mock_only_with_the_mock_push_provider(database: Database) -> None:
    class RealPush(MockPushProvider):
        name, real = "fcm", True

        def send(self, token: str, title: str, body: str, data: dict[str, str]) -> PushResult:
            raise AssertionError("an SMS row must never go to the push provider")

    nid = queue(database, recipient_type=R.STAFF, recipient_id="stf-oc1", category=C.SOS_ALERT, channel=Channel.SMS,
                phone_e164=PHONE)
    assert deliver(database, nid) == "simulated"  # default: the mock SMS alongside the mock push
    nid2 = queue(database, recipient_type=R.STAFF, recipient_id="stf-oc1", category=C.SOS_ALERT, channel=Channel.SMS,
                 phone_e164=PHONE)
    assert deliver(database, nid2, RealPush()) == "failed"  # production: no SMS provider yet, nothing sent
    failed = row(database, nid2)
    assert failed.last_error == "sms_provider_unavailable" and failed.next_attempt_at is not None


def test_emergency_contact_sms_needs_the_customers_opt_in(database: Database) -> None:
    refused = queue(database, recipient_type=R.CONTACT, recipient_id="cust-1", category=C.SOS_EMERGENCY_CONTACT,
                    channel=Channel.SMS, phone_e164=PHONE)
    assert row(database, refused).delivery_status == "suppressed"
    opt(database, SubjectType.CUSTOMER, "cust-1", "sms", "emergency_contact", True)
    allowed = queue(database, recipient_type=R.CONTACT, recipient_id="cust-1", category=C.SOS_EMERGENCY_CONTACT,
                    channel=Channel.SMS, phone_e164=PHONE)
    sms = MockSmsProvider()
    assert deliver(database, allowed, sms=sms) == "simulated" and sms.sent == [("5678", "sos_emergency_contact")]


def test_send_refuses_bad_channel_combinations(database: Database) -> None:
    with pytest.raises(ValueError, match="E.164"):
        queue(database, recipient_type=R.STAFF, recipient_id="stf-1", category=C.SOS_ALERT, channel=Channel.SMS)
    with pytest.raises(ValueError, match="E.164"):
        queue(database, recipient_type=R.STAFF, recipient_id="stf-1", category=C.SOS_ALERT, channel=Channel.SMS,
              phone_e164="98123")
    with pytest.raises(ValueError, match="SMS only"):
        queue(database, recipient_type=R.STAFF, recipient_id="stf-1", category=C.SOS_ALERT)
    with pytest.raises(ValueError, match="SMS only"):
        queue(database, recipient_type=R.CONTACT, recipient_id="cust-1", category=C.SOS_EMERGENCY_CONTACT)
    with database.session_factory() as session:
        assert list(session.scalars(select(Notification))) == []


def test_staff_never_receive_a_non_transactional_category(database: Database) -> None:
    nid = queue(database, recipient_type=R.STAFF, recipient_id="stf-1", category=C.RATING_REQUEST,
                channel=Channel.SMS, phone_e164=PHONE)
    assert row(database, nid).delivery_status == DeliveryStatus.SUPPRESSED.value


def test_existing_producers_are_unchanged(database: Database) -> None:
    """The Cycle 3 `enqueue` path (job events) still writes push rows that deliver as before."""
    from app.notifications.service import enqueue

    with database.session_factory() as session, session.begin():
        nid = enqueue(session, recipient_type=OwnerType.WORKER, recipient_id="w-1001", category=C.OFFER_NEW,
                      title="New job offer", body="Body", now=NOW).id
    assert row(database, nid).channel == "push"
    assert deliver(database, nid) == "simulated"
