"""Tests for notification worker: mock providers, retries with backoff, channel fallback, DLQ, and idempotent logging."""

import json
import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    NotificationChannel,
    NotificationLog,
    NotificationStatus,
    OccurrenceStatus,
    Reminder,
    ReminderCadence,
    ReminderOccurrence,
    User,
)
from app.services.notification_service import (
    DeliveryResult,
    NotificationPayload,
    NotificationProvider,
    ProviderRegistry,
    compute_backoff_seconds,
    process_occurrence_notification,
)


class StubProvider(NotificationProvider):
    def __init__(
        self,
        channel: NotificationChannel,
        provider_name: str,
        outcomes: list[DeliveryResult],
    ) -> None:
        self.channel = channel
        self.provider_name = provider_name
        self._outcomes = list(outcomes)
        self.calls: list[NotificationPayload] = []

    async def send(self, payload: NotificationPayload) -> DeliveryResult:
        self.calls.append(payload)
        if len(self._outcomes) > 1:
            return self._outcomes.pop(0)
        return self._outcomes[0]


async def _create_queued_occurrence(
    db: AsyncSession, user: User, channels: list[str]
) -> ReminderOccurrence:
    now = datetime.now(timezone.utc)
    reminder = Reminder(
        user_id=user.id,
        title="Car Insurance",
        amount=Decimal("180.00"),
        currency="USD",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=15,
        due_time=time(9, 0),
        timezone="UTC",
        channels=channels,
        start_date=date(2026, 1, 1),
    )
    db.add(reminder)
    await db.flush()

    occ = ReminderOccurrence(
        reminder_id=reminder.id,
        user_id=user.id,
        due_date=date(2026, 3, 15),
        due_at=now,
        scheduled_at=now,
        amount=Decimal("180.00"),
        currency="USD",
        status=OccurrenceStatus.QUEUED.value,
        queued_at=now,
    )
    db.add(occ)
    await db.commit()
    return occ


def test_exponential_backoff_bounds() -> None:
    d1 = compute_backoff_seconds(1, base_delay=10, max_delay=100, jitter=False)
    d2 = compute_backoff_seconds(2, base_delay=10, max_delay=100, jitter=False)
    d3 = compute_backoff_seconds(3, base_delay=10, max_delay=100, jitter=False)
    d5 = compute_backoff_seconds(5, base_delay=10, max_delay=100, jitter=False)
    assert (d1, d2, d3, d5) == (10, 20, 40, 100)


@pytest.mark.asyncio
async def test_worker_retries_with_backoff_then_falls_back_to_whatsapp(
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    occ = await _create_queued_occurrence(db_session, sample_user, ["push", "whatsapp", "sms"])

    push_provider = StubProvider(
        NotificationChannel.PUSH,
        "mock-push",
        [
            DeliveryResult(
                success=False,
                provider_name="mock-push",
                error_code="PUSH_TIMEOUT",
                error_message="FCM timeout",
                retryable=True,
            ),
        ],
    )
    wa_provider = StubProvider(
        NotificationChannel.WHATSAPP,
        "mock-wa",
        [
            DeliveryResult(
                success=True,
                provider_name="mock-wa",
                provider_message_id="wa-msg-42",
            )
        ],
    )
    sms_provider = StubProvider(
        NotificationChannel.SMS,
        "mock-sms",
        [DeliveryResult(success=True, provider_name="mock-sms", provider_message_id="sms-1")],
    )
    registry = ProviderRegistry(
        {
            NotificationChannel.PUSH: push_provider,
            NotificationChannel.WHATSAPP: wa_provider,
            NotificationChannel.SMS: sms_provider,
        }
    )

    # Attempt 1 on push -> fails and returns retry instruction with backoff
    out1 = await process_occurrence_notification(
        db_session,
        occurrence_id=occ.id,
        channel_index=0,
        attempt_number=1,
        registry=registry,
        max_retries=1,
    )
    assert out1.status == "retry"
    assert out1.retry_instruction is not None
    assert out1.retry_instruction.channel_index == 0
    assert out1.retry_instruction.next_attempt == 2
    assert out1.retry_instruction.countdown_seconds >= 1

    # Attempt 2 on push -> fails again (exhausts max_retries=1) and falls back immediately to WhatsApp!
    out2 = await process_occurrence_notification(
        db_session,
        occurrence_id=occ.id,
        channel_index=0,
        attempt_number=2,
        registry=registry,
        max_retries=1,
    )
    assert out2.status == "sent"
    assert out2.channel == "whatsapp"
    assert len(push_provider.calls) == 2
    assert len(wa_provider.calls) == 1
    assert len(sms_provider.calls) == 0

    await db_session.refresh(occ)
    assert occ.status == OccurrenceStatus.SENT.value

    # Re-delivery of same task must be completely idempotent (0 extra provider calls, 0 new logs)
    out3 = await process_occurrence_notification(
        db_session,
        occurrence_id=occ.id,
        channel_index=0,
        attempt_number=1,
        registry=registry,
        max_retries=1,
    )
    assert out3.status == "skipped"
    assert len(wa_provider.calls) == 1

    logs = list(
        (
            await db_session.scalars(
                select(NotificationLog).where(NotificationLog.occurrence_id == occ.id)
            )
        ).all()
    )
    assert len(logs) == 3  # 2 failed push + 1 sent whatsapp


@pytest.mark.asyncio
async def test_worker_moves_to_dlq_when_all_channels_exhausted(
    db_session: AsyncSession,
    sample_user: User,
    fake_redis,
) -> None:
    occ = await _create_queued_occurrence(db_session, sample_user, ["push", "sms"])

    fail_push = StubProvider(
        NotificationChannel.PUSH,
        "mock-push",
        [
            DeliveryResult(
                success=False,
                provider_name="mock-push",
                error_code="INVALID_TOKEN",
                error_message="Unregistered device",
                retryable=False,
            )
        ],
    )
    fail_sms = StubProvider(
        NotificationChannel.SMS,
        "mock-sms",
        [
            DeliveryResult(
                success=False,
                provider_name="mock-sms",
                error_code="CARRIER_REJECTED",
                error_message="Carrier down",
                retryable=False,
            )
        ],
    )
    registry = ProviderRegistry(
        {
            NotificationChannel.PUSH: fail_push,
            NotificationChannel.WHATSAPP: fail_push,
            NotificationChannel.SMS: fail_sms,
        }
    )

    dlq_events: list[dict] = []
    outcome = await process_occurrence_notification(
        db_session,
        occurrence_id=occ.id,
        registry=registry,
        redis=fake_redis,
        dlq_enqueue_fn=dlq_events.append,
        max_retries=0,
    )
    assert outcome.status == "dlq"
    assert len(dlq_events) == 1
    assert dlq_events[0]["occurrence_id"] == str(occ.id)

    await db_session.refresh(occ)
    assert occ.status == OccurrenceStatus.FAILED.value

    settings = get_settings()
    redis_dlq = await fake_redis.lrange(settings.notification_dlq_redis_key, 0, -1)
    assert len(redis_dlq) == 1
    assert json.loads(redis_dlq[0])["occurrence_id"] == str(occ.id)

    dlq_log = await db_session.scalar(
        select(NotificationLog).where(
            NotificationLog.occurrence_id == occ.id,
            NotificationLog.status == NotificationStatus.DLQ.value,
        )
    )
    assert dlq_log is not None
