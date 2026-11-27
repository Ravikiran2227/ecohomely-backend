"""S1-T3 (PROPOSED contract R1 section 2; WRK-PTY-001/002): Team partners. Migration 0044.

A team has one owner (the partner who created it) and up to TEAM_MAX_MEMBERS members. Every person is a separate partner
(own identity, gates, earnings); a team owner never verifies or approves anyone. People are keyed by their partner
sign-in (`auth_subject`), like the gates, because a member can join before their worker row exists.

- `worker_teams`: one row per team; one team per owner.
- `worker_team_members`: the owner (role `owner`) and members; a person has at most ONE active membership (partial unique
  index), so nobody is in two teams. Rows are never deleted: a removal or leave sets `status` and `ended_at`.
- `worker_team_invites`: an invite to a phone number. Only a SHA-256 hash of the E.164 number and a masked form are
  stored (never the number): accepting compares the hash of the caller's VERIFIED phone."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class TeamRole(StrEnum):
    OWNER = "owner"
    MEMBER = "member"


class MembershipStatus(StrEnum):
    ACTIVE = "active"
    REMOVED = "removed"
    LEFT = "left"


class InviteStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    EXPIRED = "expired"
    REVOKED = "revoked"


class PartnerType(StrEnum):
    SOLO = "solo"
    TEAM = "team"


class WorkerTeam(Base):
    __tablename__ = "worker_teams"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_subject: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


ACTIVE_ONLY = "status = 'active'"


class WorkerTeamMember(Base):
    __tablename__ = "worker_team_members"
    __table_args__ = (
        CheckConstraint(in_values("role", [r.value for r in TeamRole]), name="role_valid"),
        CheckConstraint(in_values("status", [s.value for s in MembershipStatus]), name="status_valid"),
        CheckConstraint("(status = 'active') = (ended_at IS NULL)", name="ended_when_not_active"),
        Index("uq_worker_team_members_one_active", "auth_subject", unique=True,
              sqlite_where=text(ACTIVE_ONLY), postgresql_where=text(ACTIVE_ONLY)),
        Index("ix_worker_team_members_team_status", "team_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    team_id: Mapped[str] = mapped_column(String(64), ForeignKey("worker_teams.id", ondelete="RESTRICT"), nullable=False)
    auth_subject: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    end_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class WorkerTeamInvite(Base):
    __tablename__ = "worker_team_invites"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in InviteStatus]), name="status_valid"),
        CheckConstraint("(status = 'accepted') = (accepted_by_subject IS NOT NULL)", name="accepted_by_when_accepted"),
        Index("ix_worker_team_invites_team_status", "team_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    team_id: Mapped[str] = mapped_column(String(64), ForeignKey("worker_teams.id", ondelete="RESTRICT"), nullable=False)
    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    phone_masked: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by_subject: Mapped[str] = mapped_column(String(128), nullable=False)
    accepted_by_subject: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
