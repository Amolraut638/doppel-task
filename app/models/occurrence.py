import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.notification_log import NotificationLog
    from app.models.reminder import Reminder
    from app.models.user import User


class OccurrenceStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    SENT = "sent"
    PAID = "paid"
    SNOOZED = "snoozed"
    SKIPPED = "skipped"
    FAILED = "failed"


class EscalationStage(StrEnum):
    LEAD = "lead"
    DUE_DAY = "due_day"
    OVERDUE = "overdue"


class ReminderOccurrence(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "reminder_occurrences"
    __table_args__ = (
        UniqueConstraint("reminder_id", "due_date", name="uq_occurrence_reminder_due_date"),
        Index("ix_occurrences_dispatch_due", "status", "scheduled_at", "id"),
        Index("ix_occurrences_user_status", "user_id", "status", "due_date", "id"),
        Index("ix_occurrences_user_period", "user_id", "period", "due_date"),
    )

    reminder_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("reminders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        default=OccurrenceStatus.PENDING.value,
        nullable=False,
    )
    escalation_stage: Mapped[str] = mapped_column(
        String(20),
        default=EscalationStage.DUE_DAY.value,
        nullable=False,
    )
    overdue_nudges_sent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    snooze_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    reminder: Mapped["Reminder"] = relationship(back_populates="occurrences")
    user: Mapped["User"] = relationship(back_populates="occurrences")
    notification_logs: Mapped[list["NotificationLog"]] = relationship(
        back_populates="occurrence",
        cascade="all, delete-orphan",
    )
