"""T-M2b (E-03): the service pincodes Operations approved for a partner (one row per worker and pincode).

Written at the application approval (`app.onboarding.service.decide`) and by the local seed; read by the activation gate
and by dispatch (an Instant offer goes only to a partner whose approved pincodes include the job's pincode)."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class WorkerServicePincode(Base):
    __tablename__ = "worker_service_pincodes"
    __table_args__ = (Index("ix_worker_service_pincodes_pincode", "pincode"),)

    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), primary_key=True)
    pincode: Mapped[str] = mapped_column(
        String(6), ForeignKey("service_area_pincodes.pincode", ondelete="RESTRICT"), primary_key=True)
    approved_by: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
