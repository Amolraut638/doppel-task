import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class OccurrenceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    reminder_id: uuid.UUID
    user_id: uuid.UUID
    period: str
    due_date: date
    due_at: datetime
    scheduled_at: datetime
    amount: Decimal
    currency: str
    status: str
    escalation_stage: str
    overdue_nudges_sent: int
    snooze_count: int
    snoozed_until: datetime | None
    paid_at: datetime | None
    queued_at: datetime | None
    sent_at: datetime | None
    attempt_count: int
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class OccurrenceMarkPaidRequest(BaseModel):
    paid_at: datetime | None = None

    @model_validator(mode="after")
    def ensure_utc_if_provided(self) -> "OccurrenceMarkPaidRequest":
        if self.paid_at is not None:
            if self.paid_at.tzinfo is None:
                raise ValueError("paid_at must be timezone-aware (ISO-8601 with offset or Z).")
            self.paid_at = self.paid_at.astimezone(timezone.utc)
        return self


class OccurrenceSnoozeRequest(BaseModel):
    snoozed_until: datetime | None = None
    snooze_minutes: int | None = Field(default=None, ge=1, le=43200)

    @model_validator(mode="after")
    def validate_snooze_target(self) -> "OccurrenceSnoozeRequest":
        if (self.snoozed_until is None) == (self.snooze_minutes is None):
            raise ValueError("Specify exactly one of 'snoozed_until' or 'snooze_minutes'.")
        if self.snoozed_until is not None:
            if self.snoozed_until.tzinfo is None:
                raise ValueError(
                    "snoozed_until must be timezone-aware (ISO-8601 with offset or Z)."
                )
            utc_target = self.snoozed_until.astimezone(timezone.utc)
            if utc_target <= datetime.now(timezone.utc):
                raise ValueError("snoozed_until must be in the future.")
            self.snoozed_until = utc_target
        return self
