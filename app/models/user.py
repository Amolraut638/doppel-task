from typing import TYPE_CHECKING

from sqlalchemy import Boolean, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.notification_log import NotificationLog
    from app.models.occurrence import ReminderOccurrence
    from app.models.reminder import Reminder


DEFAULT_CHANNELS = ["push", "whatsapp", "sms"]


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    phone_e164: Mapped[str | None] = mapped_column(String(20), nullable=True)
    whatsapp_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    push_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC", nullable=False)
    preferred_channels: Mapped[list[str]] = mapped_column(
        JSONType,
        default=lambda: list(DEFAULT_CHANNELS),
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    reminders: Mapped[list["Reminder"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    occurrences: Mapped[list["ReminderOccurrence"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    notification_logs: Mapped[list["NotificationLog"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
