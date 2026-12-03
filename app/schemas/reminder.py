import uuid
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.notification_log import NotificationChannel
from app.models.reminder import ReminderCadence, ReminderCategory

MAX_REMINDER_AMOUNT = Decimal("10000000.00")


def _validate_iana_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone: '{value}'") from exc
    return value


def _validate_channels(channels: list[NotificationChannel]) -> list[NotificationChannel]:
    if not channels:
        raise ValueError("At least one notification channel must be specified.")
    seen: set[NotificationChannel] = set()
    deduped: list[NotificationChannel] = []
    for ch in channels:
        if ch not in seen:
            seen.add(ch)
            deduped.append(ch)
    return deduped


class ReminderBase(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    category: ReminderCategory = ReminderCategory.BILL
    description: str | None = Field(default=None, max_length=2000)
    payee: str | None = Field(default=None, max_length=150)
    amount: Decimal = Field(
        gt=Decimal("0"),
        le=MAX_REMINDER_AMOUNT,
        max_digits=12,
        decimal_places=2,
    )
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    cadence: ReminderCadence = ReminderCadence.MONTHLY
    due_day: int = Field(ge=1, le=31)
    due_time: time = Field(default=time(9, 0))
    remind_days_before: int = Field(default=0, ge=0, le=15)
    escalate: bool = True
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    channels: list[NotificationChannel] = Field(
        default_factory=lambda: [
            NotificationChannel.PUSH,
            NotificationChannel.WHATSAPP,
            NotificationChannel.SMS,
        ]
    )
    start_date: date = Field(default_factory=date.today)
    end_date: date | None = None
    is_paused: bool = False

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Title cannot be empty or whitespace only.")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        return _validate_iana_timezone(value)

    @field_validator("channels")
    @classmethod
    def validate_channels(cls, value: list[NotificationChannel]) -> list[NotificationChannel]:
        return _validate_channels(value)

    @model_validator(mode="after")
    def validate_date_range(self) -> "ReminderBase":
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date.")
        return self


class ReminderCreate(ReminderBase):
    pass


class ReminderUpdate(BaseModel):
    version: int | None = Field(default=None, ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    category: ReminderCategory | None = None
    description: str | None = Field(default=None, max_length=2000)
    payee: str | None = Field(default=None, max_length=150)
    amount: Decimal | None = Field(
        default=None,
        gt=Decimal("0"),
        le=MAX_REMINDER_AMOUNT,
        max_digits=12,
        decimal_places=2,
    )
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    cadence: ReminderCadence | None = None
    due_day: int | None = Field(default=None, ge=1, le=31)
    due_time: time | None = None
    remind_days_before: int | None = Field(default=None, ge=0, le=15)
    escalate: bool | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    channels: list[NotificationChannel] | None = None
    start_date: date | None = None
    end_date: date | None = None
    is_paused: bool | None = None

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Title cannot be empty or whitespace only.")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_iana_timezone(value)

    @field_validator("channels")
    @classmethod
    def validate_channels(
        cls, value: list[NotificationChannel] | None
    ) -> list[NotificationChannel] | None:
        if value is None:
            return None
        return _validate_channels(value)


class ReminderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    title: str
    category: str
    description: str | None
    payee: str | None
    amount: Decimal
    currency: str
    cadence: str
    due_day: int
    due_time: time
    remind_days_before: int
    escalate: bool
    timezone: str
    channels: list[str]
    start_date: date
    end_date: date | None
    is_paused: bool
    version: int
    created_at: datetime
    updated_at: datetime
