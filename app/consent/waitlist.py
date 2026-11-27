"""T2-M1: waitlist consent (E-31) lands in the consent ledger, in the same transaction as the waitlist row.

Contract S3 / CR-T6: consent is stored on the waitlist row "until the consent ledger lands, then a ledger entry".
Session T owns `app/service_area`, so the ledger entry is written by a mapper `after_insert` listener on
`ServiceAreaWaitlist` (registered when this module is imported, from `app/db/models.py`): no service-area file
changes. The listener runs inside the flush on the same connection, so a rolled-back waitlist insert never leaves
a consent row, and a failed ledger insert fails the waitlist insert (never a waitlist entry without its ledger
entry). Rows that existed before migration 0030 are copied by the migration (`source = backfill`)."""

from typing import Any

from sqlalchemy import event, insert

from app.consent.models import ConsentRecord, ConsentSource, SubjectType
from app.service_area.status_models import ServiceAreaWaitlist


def waitlist_ref(waitlist_id: int) -> str:
    return f"waitlist:{waitlist_id}"


def _ledger_entry(_mapper: Any, connection: Any, target: ServiceAreaWaitlist) -> None:
    connection.execute(insert(ConsentRecord.__table__).values(
        subject_type=SubjectType.CUSTOMER.value, subject_id=target.customer_id,
        channel=target.consent_channel.strip().lower(), purpose=target.consent_purpose.strip().lower(), opt_in=True,
        text_version=target.consent_text_version.strip(), source=ConsentSource.WAITLIST.value,
        source_ref=waitlist_ref(target.id), recorded_by=f"customer:{target.customer_id}",
        recorded_at=target.created_at))


if not event.contains(ServiceAreaWaitlist, "after_insert", _ledger_entry):
    event.listen(ServiceAreaWaitlist, "after_insert", _ledger_entry)
