"""S1-T5 (PROPOSED contract R1 section 5; FIN-REC-001): reconciliation of provider captures against 05's records.

Rules (DECISIONS T-109..):
- A run covers one IST business day (00:00-24:00 IST) and one scope: `instant` (job payments), `tolet`, `subscription`
  or `all`. A day that has not ended yet is refused (422 `day_not_ended`).
- The provider side comes from a `ReconciliationSource` port. The mock adapter reads what 05 itself captured (the mock
  provider keeps no records of its own), so on the mock every row matches unless a test injects provider rows; the real
  Razorpay settlement adapter is a provider-adapter item and refuses to start without configuration.
- Matching is by provider payment id. Provider rows carry the order's `notes.kind` (`tolet`, `subscription`; none = a
  job payment) so a run of one scope only sees its own rows.
- Gap kinds: `missing_in_ledger` (no 05 record anywhere), `late_capture` (05 recorded it on another IST day),
  `amount_mismatch`, `status_mismatch` (provider failed, 05 captured), `refund_mismatch`, `duplicate_capture` (the
  same payment twice, or two captures of one order), `missing_at_provider` (05 captured, provider has nothing).
- A re-run of the same date and scope returns the existing run unless `rerun: true` (a new generation, audited).
- Explaining a gap records who and why; no money moves (a correction goes through E-95, two-person)."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.core.errors import ApiError, ErrorCode
from app.payments.models import Payment
from app.reconciliation.models import GapKind, GapStatus, ReconciliationGap, ReconciliationRun
from app.subscriptions.models import SubscriptionOrder
from app.tolet.models import ToletOrder

IST = timezone(timedelta(hours=5, minutes=30))  # no daylight saving


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def day_window(business_date: date) -> tuple[datetime, datetime]:
    start = datetime.combine(business_date, time(0, 0), tzinfo=IST)
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


def ist_date(moment: datetime) -> date:
    return _aware(moment).astimezone(IST).date()


@dataclass(frozen=True)
class ProviderRow:
    payment_id: str
    order_id: str | None
    amount_minor: int
    status: str  # captured | refunded | failed
    captured_at: datetime
    kind: str = "instant"  # the order's notes.kind: instant (job) | tolet | subscription
    refunded_minor: int = 0


class ReconciliationSource(Protocol):
    name: str

    def rows(self, db: Session, start: datetime, end: datetime) -> list[ProviderRow]: ...


@dataclass(frozen=True)
class LedgerRow:
    payment_id: str
    order_id: str
    ref: str  # job id or order id
    scope: str
    amount_minor: int
    refunded_minor: int
    captured_at: datetime


def _ledger(db: Session, scope: str, start: datetime | None = None, end: datetime | None = None,
            payment_ids: set[str] | None = None) -> list[LedgerRow]:
    """05's captured records of `scope` in [start, end) (or with the given payment ids)."""
    rows: list[LedgerRow] = []

    def window(model: Any) -> list[Any]:
        query = select(model).where(model.provider_payment_id.is_not(None), model.captured_at.is_not(None))
        if payment_ids is not None:
            query = query.where(model.provider_payment_id.in_(list(payment_ids)))
        else:
            query = query.where(model.captured_at >= start, model.captured_at < end)
        return list(db.scalars(query))

    if scope in ("instant", "all"):
        rows += [LedgerRow(p.provider_payment_id, p.provider_order_id, p.job_id, "instant", p.amount_minor,
                           p.refunded_minor, p.captured_at) for p in window(Payment)]
    if scope in ("tolet", "all"):
        rows += [LedgerRow(o.provider_payment_id, o.provider_order_id, o.id, "tolet", o.amount_minor, 0, o.captured_at)
                 for o in window(ToletOrder)]
    if scope in ("subscription", "all"):
        rows += [LedgerRow(o.provider_payment_id, o.provider_order_id, o.id, "subscription", o.amount_minor, 0,
                           o.captured_at) for o in window(SubscriptionOrder)]
    return rows


@dataclass
class MockReconciliationSource:
    """Development / test: the mock provider has no records of its own, so its "report" is what 05 captured in the
    window. `extra` rows (tests) are added as if the provider reported them."""

    name: str = "mock"
    extra: list[ProviderRow] = field(default_factory=list)

    def rows(self, db: Session, start: datetime, end: datetime) -> list[ProviderRow]:
        own = [ProviderRow(r.payment_id, r.order_id, r.amount_minor, "refunded" if r.refunded_minor else "captured",
                           r.captured_at, r.scope, r.refunded_minor) for r in _ledger(db, "all", start, end)]
        return own + [r for r in self.extra if start <= _aware(r.captured_at) < end]


def coupon_discounts(db: Session, business_date: date) -> dict[str, int]:
    """Contract 17.2 C2 (project-head decision 19 Nov 2026): until a general ledger exists, the `coupon_discount` is
    recorded in `coupon_redemptions` and shown with each Instant reconciliation day: the redemptions whose job had its
    first capture on that IST day, the discount they carry (ECOHOMELY-funded; the captured amounts are already net of
    it, so they never show as gaps), and the part since returned on a full refund. Read-only."""
    from app.marketing.coupon_models import CouponRedemption

    start, end = day_window(business_date)
    first = (select(Payment.job_id, func.min(Payment.captured_at).label("at"))
             .where(Payment.captured_at.is_not(None)).group_by(Payment.job_id).subquery())
    rows = list(db.execute(select(CouponRedemption.discount_minor, CouponRedemption.status,
                                  CouponRedemption.cancel_reason)
                           .join(first, first.c.job_id == CouponRedemption.job_id)
                           .where(first.c.at >= start, first.c.at < end)))
    return {"redemptions": len(rows), "discount_minor": sum(d for d, _, _ in rows),
            "returned_on_full_refund_minor": sum(d for d, s, r in rows if s == "cancelled" and r == "full_refund")}


def build_source(settings: Any) -> ReconciliationSource | None:
    """The mock adapter with the mock payment provider; None otherwise (503 until the real settlement adapter exists)."""
    return MockReconciliationSource() if getattr(settings, "payment_provider", "mock") == "mock" else None


@dataclass(frozen=True)
class Gap:
    kind: str
    scope: str
    payment_ref: str | None
    ref: str | None
    provider_amount: int | None
    ledger_amount: int | None


def compare(db: Session, scope: str, business_date: date, provider: list[ProviderRow]) -> tuple[int, int, int,
                                                                                                    list[Gap]]:
    """(provider_rows, ledger_rows, matched, gaps) for one day and scope. Read-only."""
    start, end = day_window(business_date)
    mine = [r for r in provider if scope == "all" or r.kind == scope]
    ledger = _ledger(db, scope, start, end)
    by_payment = {r.payment_id: r for r in ledger}
    known = {r.payment_id: r for r in _ledger(db, scope, payment_ids={r.payment_id for r in mine})} if mine else {}
    gaps: list[Gap] = []
    counts = Counter(r.payment_id for r in mine)
    orders = Counter(r.order_id for r in mine if r.order_id and r.status != "failed")
    seen: set[str] = set()
    matched = 0
    for row in mine:
        if counts[row.payment_id] > 1 or (row.order_id and orders[row.order_id] > 1):
            if row.payment_id not in seen:
                gaps.append(Gap(GapKind.DUPLICATE_CAPTURE.value, row.kind, row.payment_id, row.order_id,
                                row.amount_minor, None))
            seen.add(row.payment_id)
            continue
        seen.add(row.payment_id)
        record = by_payment.get(row.payment_id) or known.get(row.payment_id)
        if record is None:
            gaps.append(Gap(GapKind.MISSING_IN_LEDGER.value, row.kind, row.payment_id, row.order_id, row.amount_minor,
                            None))
            continue
        gap = None
        if row.status == "failed":
            gap = GapKind.STATUS_MISMATCH
        elif row.amount_minor != record.amount_minor:
            gap = GapKind.AMOUNT_MISMATCH
        elif row.refunded_minor != record.refunded_minor:
            gap = GapKind.REFUND_MISMATCH
        elif ist_date(record.captured_at) != business_date:
            gap = GapKind.LATE_CAPTURE
        if gap is None:
            matched += 1
        else:
            gaps.append(Gap(gap.value, record.scope, row.payment_id, record.ref, row.amount_minor,
                            record.amount_minor))
    for record in ledger:
        if record.payment_id not in seen:
            gaps.append(Gap(GapKind.MISSING_AT_PROVIDER.value, record.scope, record.payment_id, record.ref, None,
                            record.amount_minor))
    return len(mine), len(ledger), matched, gaps


def run(db: Session, source: ReconciliationSource, *, business_date: date, scope: str, rerun: bool, actor: str,
        roles: tuple[str, ...], now: datetime) -> tuple[ReconciliationRun, bool]:
    """(run, created). The existing run of the date and scope is answered again unless `rerun`."""
    if business_date >= ist_date(now):
        raise ApiError(ErrorCode.VALIDATION, "That IST day has not ended yet.", details={"reason": "day_not_ended"})
    latest = db.scalar(select(ReconciliationRun).where(ReconciliationRun.business_date == business_date.isoformat(),
                                                       ReconciliationRun.scope == scope)
                       .order_by(ReconciliationRun.generation.desc()).limit(1))
    if latest is not None and not rerun:
        return latest, False
    start, end = day_window(business_date)
    provider_rows, ledger_rows, matched, gaps = compare(db, scope, business_date, source.rows(db, start, end))
    seq = (db.scalar(select(func.max(ReconciliationRun.seq))) or 0) + 1
    row = ReconciliationRun(id=f"rc-{seq}", seq=seq, business_date=business_date.isoformat(), scope=scope,
                            generation=(latest.generation + 1) if latest else 1, status="completed",
                            source=source.name, provider_rows=provider_rows, ledger_rows=ledger_rows,
                            matched=matched, gaps=len(gaps), created_by=actor, created_at=now)
    db.add(row)
    db.flush()
    for gap in gaps:
        db.add(ReconciliationGap(id=f"gap-{uuid4().hex[:20]}", run_id=row.id, kind=gap.kind, scope=gap.scope,
                                 payment_ref=gap.payment_ref, job_or_order_ref=gap.ref,
                                 provider_amount_minor=gap.provider_amount, ledger_amount_minor=gap.ledger_amount,
                                 status=GapStatus.OPEN.value, created_at=now))
    db.flush()
    audit(db, kind="reconciliation.rerun" if latest else "reconciliation.run", actor=actor, subject=row.id, now=now,
          roles=roles, after={"business_date": row.business_date, "scope": scope, "gaps": len(gaps)})
    return row, True


def explain(db: Session, gap_id: str, *, reason_code: str, note: str | None, actor: str, roles: tuple[str, ...],
            now: datetime) -> ReconciliationGap:
    gap = db.get(ReconciliationGap, gap_id)
    if gap is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Gap not found.", details={"reason": "gap_not_found"})
    if gap.status == GapStatus.EXPLAINED.value:
        raise ApiError(ErrorCode.CONFLICT, "This gap is already explained.", details={"reason": "gap_already_explained"})
    gap.status, gap.reason_code, gap.note = GapStatus.EXPLAINED.value, reason_code, note
    gap.explained_by, gap.explained_at = actor, now
    db.flush()
    audit(db, kind="reconciliation.gap_explained", actor=actor, subject=gap.id, now=now, roles=roles,
          reason_code=reason_code, after={"run_id": gap.run_id, "kind": gap.kind, "note": note})
    return gap


def daily(database: Any, settings: Any, now: datetime) -> dict[str, Any]:
    """Scheduler task `reconciliation_daily`: once the IST clock is past RECONCILIATION_DAILY_HOUR_IST, the previous IST
    day, scope `all`, if it has no run yet (idempotent: a second call does nothing)."""
    local = _aware(now).astimezone(IST)
    if local.hour < settings.reconciliation_daily_hour_ist:
        return {"skipped": "before_hour"}
    source = build_source(settings)
    if source is None:
        return {"skipped": "source_not_configured"}
    target = local.date() - timedelta(days=1)
    with database.session_factory() as session, session.begin():
        row, created = run(session, source, business_date=target, scope="all", rerun=False, actor="system:scheduler",
                           roles=(), now=now)
        return {"run_id": row.id, "created": created, "gaps": row.gaps}
