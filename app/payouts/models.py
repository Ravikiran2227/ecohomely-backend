"""T2-M4: payout tables (migration 0036). NEW / RECONSTRUCTED.

- `payout_holds`: a worker's payouts wait while a hold runs (IAM-MPN-003: 24 hours after a bank or MPIN change).
- `payout_week_closures`: one row per closed payout week (closed Sunday 23:59 IST, E-113).
- `payout_lines`: one row per worker and closed week: what was earned that week plus what was carried in equals what is
  payable plus what is carried forward (below the minimum, or held). The database checks that arithmetic.
- `payout_batches`: FO proposes the payable lines of a week, a FA or SA who is not the proposer approves (approval kind
  `payout_batch`), FO records the (mock) bank transfers; one live batch per week."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String,
                        UniqueConstraint, text)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class LineState(StrEnum):
    PAYABLE = "payable"  # amount_minor > 0, waiting for a batch / transfer
    CARRIED = "carried"  # below the minimum: everything carries forward
    HELD = "held"  # a hold was active at the close: everything carries forward
    PAID = "paid"


class BatchState(StrEnum):
    PENDING = "pending"  # waiting for the second person
    APPROVED = "approved"
    REJECTED = "rejected"
    PAID = "paid"


def _in(column: str, values: list[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class PayoutHold(Base):
    __tablename__ = "payout_holds"
    __table_args__ = (
        CheckConstraint("hold_until > starts_at", name="ends_after_start"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_not_blank"),
        Index("ix_payout_holds_worker", "worker_id", "hold_until"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    reason: Mapped[str] = mapped_column(String(100), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    hold_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_by: Mapped[str] = mapped_column(String(128), nullable=False)


class HoldProposalState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"  # the hold was placed (`hold_id`)
    REJECTED = "rejected"


class PayoutHoldProposal(Base):
    """10I decision (migration 0041): a payout hold is proposed by a Finance officer (FO) and placed only when a
    DIFFERENT Finance approver (FA) approves; the hold then runs PAYOUT_HOLD_HOURS from the approval."""

    __tablename__ = "payout_hold_proposals"
    __table_args__ = (
        CheckConstraint("state IN ('pending', 'approved', 'rejected')", name="state_valid"),
        CheckConstraint("reason IN ('bank_changed', 'mpin_changed', 'other')", name="reason_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name="two_different_people"),
        CheckConstraint("(state = 'pending') = (decided_at IS NULL)", name="decision_recorded"),
        CheckConstraint("(state = 'approved') = (hold_id IS NOT NULL)", name="approved_iff_hold"),
        Index("uq_payout_hold_proposals_pending", "worker_id", unique=True,
              postgresql_where=text("state = 'pending'"), sqlite_where=text("state = 'pending'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    reason: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    proposed_by: Mapped[str] = mapped_column(String(128), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    hold_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("payout_holds.id", ondelete="RESTRICT"),
                                                nullable=True)

class PayoutWeekClosure(Base):
    __tablename__ = "payout_week_closures"
    __table_args__ = (CheckConstraint("length(week) = 8", name="week_format"),)

    week: Mapped[str] = mapped_column(String(8), primary_key=True)
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_by: Mapped[str] = mapped_column(String(128), nullable=False)
    minimum_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)


class PayoutBatch(Base):
    __tablename__ = "payout_batches"
    __table_args__ = (
        CheckConstraint(_in("state", [s.value for s in BatchState]), name="state_valid"),
        CheckConstraint("total_minor > 0 AND line_count > 0", name="not_empty"),
        CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name="two_different_people"),
        CheckConstraint("(state = 'pending') = (decided_by IS NULL)", name="decided_iff_not_pending"),
        CheckConstraint("(state = 'paid') = (paid_at IS NOT NULL)", name="paid_iff_paid_at"),
        Index("uq_payout_batches_live_week", "week", unique=True, postgresql_where=text("state <> 'rejected'"),
              sqlite_where=text("state <> 'rejected'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    week: Mapped[str] = mapped_column(String(8), ForeignKey("payout_week_closures.week", ondelete="RESTRICT"),
                                      nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    total_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    line_count: Mapped[int] = mapped_column(Integer, nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(500), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    paid_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PayoutLine(Base):
    __tablename__ = "payout_lines"
    __table_args__ = (
        UniqueConstraint("week", "worker_id", name="uq_payout_lines_week_worker"),
        CheckConstraint(_in("state", [s.value for s in LineState]), name="state_valid"),
        CheckConstraint("earned_minor >= 0 AND carried_in_minor >= 0 AND amount_minor >= 0 "
                        "AND carry_forward_minor >= 0", name="not_negative"),
        CheckConstraint("earned_minor + carried_in_minor = amount_minor + carry_forward_minor", name="sums_match"),
        CheckConstraint("(state IN ('payable', 'paid')) = (amount_minor > 0 AND carry_forward_minor = 0)",
                        name="payable_or_carried"),
        CheckConstraint("(state = 'paid') = (paid_at IS NOT NULL AND transfer_reference IS NOT NULL)",
                        name="paid_iff_transferred"),
        Index("ix_payout_lines_worker", "worker_id", "week"),
        Index("ix_payout_lines_batch", "batch_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    week: Mapped[str] = mapped_column(String(8), ForeignKey("payout_week_closures.week", ondelete="RESTRICT"),
                                      nullable=False)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    earned_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    carried_in_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    carry_forward_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    carried_to_week: Mapped[str | None] = mapped_column(String(8), nullable=True)
    batch_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("payout_batches.id", ondelete="RESTRICT"),
                                                 nullable=True)
    transfer_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PayoutLineEntry(Base):
    """H1 (REVIEW_S1, migration 0043): which ledger entry was counted in which payout line, once (primary key = the
    entry). The week close counts every entry of its week AND every earlier entry not linked yet (an entry that landed in
    an already-closed week); the latter go into the line as carried in (`late`). Append-only (migration triggers)."""

    __tablename__ = "payout_line_entries"
    __table_args__ = (Index("ix_payout_line_entries_line", "line_id"),)

    entry_id: Mapped[int] = mapped_column(Integer, ForeignKey("earning_entries.id", ondelete="RESTRICT"),
                                          primary_key=True)
    line_id: Mapped[int] = mapped_column(Integer, ForeignKey("payout_lines.id", ondelete="RESTRICT"), nullable=False)
    late: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
