"""Tests for notification worker: mock providers, retries with backoff, channel fallback, circuit breaker, escalation, DLQ, and idempotent logging."""

import json
from datetime import date, datetime, time, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    EscalationStage,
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
    ProviderCircuitBreaker,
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
    db: AsyncSession,
    user: User,
    channels: list[str],
    *,
    title: str = "Car Insurance",
    escalate: bool = False,
    escalation_stage: EscalationStage = EscalationStage.DUE_DAY,
) -> ReminderOccurrence:
    now = datetime.now(timezone.utc)
    reminder = Reminder(
        user_id=user.id,
        title=title,
        amount=Decimal("180.00"),
        currency="USD",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=15,
        due_time=time(9, 0),
        escalate=escalate,
        timezone="UTC",
        channels=channels,
        start_date=date(2026, 1, 1),
    )
    db.add(reminder)
    await db.flush()

    occ = ReminderOccurrence(
        reminder_id=reminder.id,
        user_id=user.id,
        period="2026-03",
        due_date=date(2026, 3, 15),
        due_at=now,
        scheduled_at=now,
        amount=Decimal("180.00"),
        currency="USD",
        status=OccurrenceStatus.QUEUED.value,
        escalation_stage=escalation_stage.value,
        queued_at=now,
    )
    db.add(occ)
    await db.commit()
    return occ


def test_exponential_backoff_bounds() -> None:
    d1 = compute_backoff_seconds(1, base_delay=60, max_delay=1800, jitter=False)
    d2 = compute_backoff_seconds(2, base_delay=60, max_delay=1800, jitter=False)
    d3 = compute_backoff_seconds(3, base_delay=60, max_delay=1800, jitter=False)
    d6 = compute_backoff_seconds(6, base_delay=60, max_delay=1800, jitter=False)
    assert (d1, d2, d3, d6) == (60, 120, 240, 1800)


@pytest.mark.asyncio
async def test_worker_retries_with_backoff_then_falls_back_to_whatsapp(
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    occ = await _create_queued_occurrence(
        db_session, sample_user, ["push", "whatsapp", "sms"], escalate=False
    )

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
    assert len(logs) == 3


@pytest.mark.asyncio
async def test_escalation_chain_lead_due_day_and_overdue_nudges(
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    occ = await _create_queued_occurrence(
        db_session,
        sample_user,
        ["push"],
        escalate=True,
        escalation_stage=EscalationStage.LEAD,
    )
    push_ok = StubProvider(
        NotificationChannel.PUSH,
        "mock-push",
        [DeliveryResult(success=True, provider_name="mock-push", provider_message_id="p-1")],
    )
    registry = ProviderRegistry(
        {
            NotificationChannel.PUSH: push_ok,
            NotificationChannel.WHATSAPP: push_ok,
            NotificationChannel.SMS: push_ok,
        }
    )

    # 1. Lead notification fires -> transitions to due_day (status=pending)
    out_lead = await process_occurrence_notification(
        db_session, occurrence_id=occ.id, registry=registry
    )
    assert out_lead.status == "sent"
    assert out_lead.escalation_stage == "lead"
    await db_session.refresh(occ)
    assert occ.status == OccurrenceStatus.PENDING.value
    assert occ.escalation_stage == EscalationStage.DUE_DAY.value

    # 2. Due-day notification fires -> transitions to overdue (status=pending)
    occ.status = OccurrenceStatus.QUEUED.value
    await db_session.commit()
    out_due = await process_occurrence_notification(
        db_session, occurrence_id=occ.id, registry=registry
    )
    assert out_due.status == "sent"
    assert out_due.escalation_stage == "due_day"
    await db_session.refresh(occ)
    assert occ.status == OccurrenceStatus.PENDING.value
    assert occ.escalation_stage == EscalationStage.OVERDUE.value

    # 3. 7 daily overdue nudges fire -> final nudge marks status=sent
    max_nudges = get_settings().max_overdue_nudges
    for idx in range(max_nudges):
        occ.status = OccurrenceStatus.QUEUED.value
        await db_session.commit()
        out_nudge = await process_occurrence_notification(
            db_session, occurrence_id=occ.id, registry=registry
        )
        assert out_nudge.status == "sent"
        assert out_nudge.escalation_stage == "overdue"
        await db_session.refresh(occ)
        assert occ.overdue_nudges_sent == idx + 1

    assert occ.status == OccurrenceStatus.SENT.value
    assert len(push_ok.calls) == 2 + max_nudges


@pytest.mark.asyncio
async def test_circuit_breaker_skips_open_channel_and_falls_back(
    db_session: AsyncSession,
    sample_user: User,
    fake_redis,
) -> None:
    occ1 = await _create_queued_occurrence(
        db_session, sample_user, ["push", "whatsapp"], title="Insurance 1", escalate=False
    )
    occ2 = await _create_queued_occurrence(
        db_session, sample_user, ["push", "whatsapp"], title="Insurance 2", escalate=False
    )

    push_fail = StubProvider(
        NotificationChannel.PUSH,
        "mock-push",
        [
            DeliveryResult(
                success=False,
                provider_name="mock-push",
                error_code="DOWN",
                error_message="Service unavailable",
                retryable=False,
            )
        ],
    )
    wa_ok = StubProvider(
        NotificationChannel.WHATSAPP,
        "mock-wa",
        [DeliveryResult(success=True, provider_name="mock-wa", provider_message_id="wa-1")],
    )
    registry = ProviderRegistry(
        {
            NotificationChannel.PUSH: push_fail,
            NotificationChannel.WHATSAPP: wa_ok,
            NotificationChannel.SMS: wa_ok,
        }
    )
    breaker = ProviderCircuitBreaker(redis=fake_redis, failure_threshold=1, cooldown_seconds=60)

    # First occurrence hits push once, trips circuit breaker (threshold=1), falls back to WhatsApp
    out1 = await process_occurrence_notification(
        db_session,
        occurrence_id=occ1.id,
        registry=registry,
        circuit_breaker=breaker,
        redis=fake_redis,
        max_retries=0,
    )
    assert out1.status == "sent"
    assert out1.channel == "whatsapp"
    assert len(push_fail.calls) == 1

    # Second occurrence sees open circuit for push and skips directly to WhatsApp (0 push calls!)
    out2 = await process_occurrence_notification(
        db_session,
        occurrence_id=occ2.id,
        registry=registry,
        circuit_breaker=breaker,
        redis=fake_redis,
        max_retries=0,
    )
    assert out2.status == "sent"
    assert out2.channel == "whatsapp"
    assert len(push_fail.calls) == 1  # Push was bypassed while circuit is open!
    assert len(wa_ok.calls) == 2


@pytest.mark.asyncio
async def test_worker_moves_to_dlq_when_all_channels_exhausted(
    db_session: AsyncSession,
    sample_user: User,
    fake_redis,
) -> None:
    occ = await _create_queued_occurrence(
        db_session, sample_user, ["push", "sms"], escalate=False
    )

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
