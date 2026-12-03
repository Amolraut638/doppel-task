import uuid
from datetime import date, datetime, time
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.models.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.user import DEFAULT_CHANNELS

if TYPE_CHECKING:
    from app.models.occurrence import ReminderOccurrence
    from app.models.user import User


class ReminderCadence(StrEnum):
    MONTHLY = "monthly"
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"
    ONE_TIME = "one_time"


class ReminderCategory(StrEnum):
    SALARY = "SALARY"
    BILL = "BILL"
    OTHER = "OTHER"


class Reminder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "reminders"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_reminders_amount_positive"),
        CheckConstraint("due_day >= 1 AND due_day <= 31", name="ck_reminders_due_day_range"),
        CheckConstraint(
            "remind_days_before >= 0 AND remind_days_before <= 30",
            name="ck_reminders_remind_days_range",
        ),
        CheckConstraint("version >= 1", name="ck_reminders_version_positive"),
        Index("ix_reminders_user_active", "user_id", "deleted_at", "created_at", "id"),
        Index("ix_reminders_generator", "deleted_at", "is_paused", "start_date", "end_date"),
        Index(
            "uq_reminders_user_title_category_active",
            "user_id",
            "title",
            "category",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(
        String(20),
        default=ReminderCategory.BILL.value,
        nullable=False,
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    payee: Mapped[str | None] = mapped_column(String(150), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    cadence: Mapped[str] = mapped_column(
        String(20),
        default=ReminderCadence.MONTHLY.value,
        nullable=False,
    )
    due_day: Mapped[int] = mapped_column(Integer, nullable=False)
    due_time: Mapped[time] = mapped_column(Time, default=time(9, 0), nullable=False)
    remind_days_before: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    escalate: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC", nullable=False)
    channels: Mapped[list[str]] = mapped_column(
        JSONType,
        default=lambda: list(DEFAULT_CHANNELS),
        nullable=False,
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User"] = relationship(back_populates="reminders")
    occurrences: Mapped[list["ReminderOccurrence"]] = relationship(
        back_populates="reminder",
        cascade="all, delete-orphan",
    )
