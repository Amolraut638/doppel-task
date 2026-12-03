import json
import logging
import random
import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.models.base import utc_now
from app.models.notification_log import NotificationChannel, NotificationLog, NotificationStatus
from app.models.occurrence import OccurrenceStatus, ReminderOccurrence
from app.models.user import User

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class NotificationPayload:
    occurrence_id: uuid.UUID
    user_id: uuid.UUID
    channel: NotificationChannel
    recipient: str
    title: str
    message: str
    amount: Decimal
    currency: str
    due_date: date


@dataclass(slots=True)
class DeliveryResult:
    success: bool
    provider_name: str
    provider_message_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = True


class NotificationProvider(ABC):
    """Abstract interface for notification delivery channels."""

    channel: NotificationChannel
    provider_name: str

    @abstractmethod
    async def send(self, payload: NotificationPayload) -> DeliveryResult:
        """Send a notification and return a structured DeliveryResult."""


class BaseMockProvider(NotificationProvider):
    def __init__(self, failure_rate: float | None = None) -> None:
        settings = get_settings()
        self.failure_rate = (
            settings.mock_provider_failure_rate if failure_rate is None else failure_rate
        )

    async def send(self, payload: NotificationPayload) -> DeliveryResult:
        if self.failure_rate > 0 and random.random() < self.failure_rate:
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                error_code="PROVIDER_TRANSIENT_ERROR",
                error_message=f"Simulated transient failure on {self.channel.value}",
                retryable=True,
            )
        return DeliveryResult(
            success=True,
            provider_name=self.provider_name,
            provider_message_id=f"{self.channel.value}-{uuid.uuid4().hex[:16]}",
        )


class MockPushProvider(BaseMockProvider):
    channel = NotificationChannel.PUSH
    provider_name = "mock-fcm-apns"


class MockWhatsAppProvider(BaseMockProvider):
    channel = NotificationChannel.WHATSAPP
    provider_name = "mock-whatsapp-cloud"


class MockSMSProvider(BaseMockProvider):
    channel = NotificationChannel.SMS
    provider_name = "mock-twilio-sms"


class ProviderRegistry:
    def __init__(self, providers: dict[NotificationChannel, NotificationProvider] | None = None) -> None:
        self._providers: dict[NotificationChannel, NotificationProvider] = providers or {
            NotificationChannel.PUSH: MockPushProvider(),
            NotificationChannel.WHATSAPP: MockWhatsAppProvider(),
            NotificationChannel.SMS: MockSMSProvider(),
        }

    def get(self, channel: NotificationChannel) -> NotificationProvider:
        provider = self._providers.get(channel)
        if provider is None:
            raise ValueError(f"No provider registered for channel '{channel.value}'")
        return provider


def compute_backoff_seconds(
    attempt_number: int,
    *,
    base_delay: int | None = None,
    max_delay: int | None = None,
    jitter: bool = True,
) -> int:
    settings = get_settings()
    base = base_delay if base_delay is not None else settings.notification_retry_base_delay_seconds
    cap = max_delay if max_delay is not None else settings.notification_retry_max_delay_seconds
    delay = min(cap, base * (2 ** max(0, attempt_number - 1)))
    if jitter:
        delay = max(1, int(delay * random.uniform(0.8, 1.2)))
    return int(delay)


def resolve_recipient(user: User, channel: NotificationChannel) -> str | None:
    if channel == NotificationChannel.PUSH:
        return user.push_token
    if channel == NotificationChannel.WHATSAPP:
        return user.whatsapp_number or user.phone_e164
    if channel == NotificationChannel.SMS:
        return user.phone_e164
    return None


@dataclass(slots=True)
class RetryInstruction:
    occurrence_id: uuid.UUID
    channel_index: int
    next_attempt: int
    countdown_seconds: int
    reason: str


@dataclass(slots=True)
class NotificationOutcome:
    status: str  # "sent", "retry", "dlq", "skipped"
    channel: str | None = None
    attempt_number: int = 0
    retry_instruction: RetryInstruction | None = None
    dlq_payload: dict[str, Any] | None = None


async def _insert_idempotent_log(
    db: AsyncSession,
    *,
    occurrence_id: uuid.UUID,
    user_id: uuid.UUID,
    channel: str,
    attempt_number: int,
    status: NotificationStatus,
    provider_name: str,
    idempotency_key: str,
    payload: dict[str, Any],
    provider_message_id: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    sent_at: datetime | None = None,
) -> bool:
    """Insert a NotificationLog row idempotently via ON CONFLICT DO NOTHING."""
    values = {
        "id": uuid.uuid4(),
        "occurrence_id": occurrence_id,
        "user_id": user_id,
        "channel": channel,
        "attempt_number": attempt_number,
        "status": status.value,
        "provider_name": provider_name,
        "provider_message_id": provider_message_id,
        "error_code": error_code,
        "error_message": error_message,
        "idempotency_key": idempotency_key,
        "payload": payload,
        "sent_at": sent_at,
        "created_at": utc_now(),
    }
    dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect_name == "sqlite":
        stmt = (
            sqlite_insert(NotificationLog)
            .values(values)
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
        )
    else:
        stmt = (
            pg_insert(NotificationLog)
            .values(values)
            .on_conflict_do_nothing(constraint="uq_notification_log_idempotency_key")
        )
    res = await db.execute(stmt)
    return (res.rowcount or 0) > 0


async def _push_to_dlq(
    redis: AsyncRedis | None,
    dlq_key: str,
    dlq_record: dict[str, Any],
    dlq_enqueue_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    if redis is not None:
        await redis.lpush(dlq_key, json.dumps(dlq_record, default=str))
    if dlq_enqueue_fn is not None:
        res = dlq_enqueue_fn(dlq_record)
        if isinstance(res, Awaitable):
            await res


async def process_occurrence_notification(
    db: AsyncSession,
    *,
    occurrence_id: uuid.UUID,
    channel_index: int = 0,
    attempt_number: int = 1,
    registry: ProviderRegistry | None = None,
    redis: AsyncRedis | None = None,
    dlq_enqueue_fn: Callable[[dict[str, Any]], Any] | None = None,
    max_retries: int | None = None,
    inline_backoff_fallback: bool = False,
) -> NotificationOutcome:
    """
    Deliver a notification for `occurrence_id` with:
    - Idempotent logging (deduplicated via unique `idempotency_key`)
    - Per-channel retries with exponential backoff
    - Ordered channel fallback (e.g. push -> whatsapp -> sms)
    - Dead Letter Queue (DLQ) when all channels and retries fail
    """
    settings = get_settings()
    retries_allowed = settings.notification_max_retries if max_retries is None else max_retries
    providers = registry or ProviderRegistry()

    stmt = (
        select(ReminderOccurrence)
        .options(
            selectinload(ReminderOccurrence.reminder),
            selectinload(ReminderOccurrence.user),
        )
        .where(ReminderOccurrence.id == occurrence_id)
    )
    occ = await db.scalar(stmt)
    if occ is None:
        return NotificationOutcome(status="skipped")

    if occ.status in {
        OccurrenceStatus.PAID.value,
        OccurrenceStatus.SKIPPED.value,
        OccurrenceStatus.SENT.value,
    }:
        return NotificationOutcome(status="skipped")

    # Idempotency guard: if a sent log already exists for this occurrence, mark sent & skip.
    already_sent = await db.scalar(
        select(NotificationLog).where(
            NotificationLog.occurrence_id == occurrence_id,
            NotificationLog.status == NotificationStatus.SENT.value,
        )
    )
    if already_sent is not None:
        occ.status = OccurrenceStatus.SENT.value
        occ.sent_at = already_sent.sent_at or utc_now()
        await db.commit()
        return NotificationOutcome(status="skipped", channel=already_sent.channel)

    reminder = occ.reminder
    user = occ.user
    if reminder.deleted_at is not None or reminder.is_paused or not user.is_active:
        occ.status = OccurrenceStatus.SKIPPED.value
        occ.updated_at = utc_now()
        await db.commit()
        return NotificationOutcome(status="skipped")

    raw_channels = reminder.channels or user.preferred_channels or ["push", "whatsapp", "sms"]
    channels = [NotificationChannel(c) for c in raw_channels]

    idx = channel_index
    att = attempt_number

    while idx < len(channels):
        channel = channels[idx]
        recipient = resolve_recipient(user, channel)
        provider = providers.get(channel)

        if not recipient:
            await _insert_idempotent_log(
                db,
                occurrence_id=occ.id,
                user_id=user.id,
                channel=channel.value,
                attempt_number=att,
                status=NotificationStatus.FAILED,
                provider_name=provider.provider_name,
                idempotency_key=f"occ:{occ.id}:ch:{channel.value}:att:{att}:no-recipient",
                payload={"reason": "missing_recipient"},
                error_code="MISSING_RECIPIENT",
                error_message=f"User has no destination configured for {channel.value}.",
            )
            idx += 1
            att = 1
            continue

        idem_key = f"occ:{occ.id}:ch:{channel.value}:att:{att}"
        existing_attempt = await db.scalar(
            select(NotificationLog).where(NotificationLog.idempotency_key == idem_key)
        )
        if existing_attempt is not None:
            if existing_attempt.status == NotificationStatus.SENT.value:
                occ.status = OccurrenceStatus.SENT.value
                occ.sent_at = existing_attempt.sent_at or utc_now()
                await db.commit()
                return NotificationOutcome(
                    status="sent", channel=channel.value, attempt_number=att
                )
            # Prior attempt with this exact key already failed; advance safely without double-send.
            if att <= retries_allowed:
                att += 1
            else:
                idx += 1
                att = 1
            continue

        payload = NotificationPayload(
            occurrence_id=occ.id,
            user_id=user.id,
            channel=channel,
            recipient=recipient,
            title=f"Payment Due: {reminder.title}",
            message=(
                f"Reminder: {reminder.title} ({occ.amount} {occ.currency}) "
                f"is due on {occ.due_date.isoformat()}."
            ),
            amount=occ.amount,
            currency=occ.currency,
            due_date=occ.due_date,
        )
        payload_dict = {
            "occurrence_id": str(payload.occurrence_id),
            "recipient": payload.recipient,
            "title": payload.title,
            "message": payload.message,
            "amount": str(payload.amount),
            "currency": payload.currency,
            "due_date": payload.due_date.isoformat(),
        }

        result = await provider.send(payload)
        now = utc_now()
        occ.attempt_count += 1
        occ.updated_at = now

        if result.success:
            await _insert_idempotent_log(
                db,
                occurrence_id=occ.id,
                user_id=user.id,
                channel=channel.value,
                attempt_number=att,
                status=NotificationStatus.SENT,
                provider_name=result.provider_name,
                idempotency_key=idem_key,
                payload=payload_dict,
                provider_message_id=result.provider_message_id,
                sent_at=now,
            )
            occ.status = OccurrenceStatus.SENT.value
            occ.sent_at = now
            occ.last_error = None
            await db.commit()
            return NotificationOutcome(
                status="sent",
                channel=channel.value,
                attempt_number=att,
            )

        # Delivery failed
        await _insert_idempotent_log(
            db,
            occurrence_id=occ.id,
            user_id=user.id,
            channel=channel.value,
            attempt_number=att,
            status=NotificationStatus.FAILED,
            provider_name=result.provider_name,
            idempotency_key=idem_key,
            payload=payload_dict,
            error_code=result.error_code,
            error_message=result.error_message,
        )
        occ.last_error = f"[{channel.value}] {result.error_code}: {result.error_message}"

        if result.retryable and att <= retries_allowed:
            if inline_backoff_fallback:
                att += 1
                continue
            await db.commit()
            countdown = compute_backoff_seconds(att)
            return NotificationOutcome(
                status="retry",
                channel=channel.value,
                attempt_number=att,
                retry_instruction=RetryInstruction(
                    occurrence_id=occ.id,
                    channel_index=idx,
                    next_attempt=att + 1,
                    countdown_seconds=countdown,
                    reason=occ.last_error,
                ),
            )

        # Exhausted retries on current channel (or non-retryable); fall back to next channel
        idx += 1
        att = 1

    # All channels and retries exhausted -> Dead Letter Queue (DLQ)
    now = datetime.now(timezone.utc)
    occ.status = OccurrenceStatus.FAILED.value
    occ.updated_at = now

    dlq_record = {
        "occurrence_id": str(occ.id),
        "reminder_id": str(occ.reminder_id),
        "user_id": str(occ.user_id),
        "due_date": occ.due_date.isoformat(),
        "channels_attempted": [c.value for c in channels],
        "attempt_count": occ.attempt_count,
        "last_error": occ.last_error,
        "failed_at": now.isoformat(),
    }

    inserted_dlq = await _insert_idempotent_log(
        db,
        occurrence_id=occ.id,
        user_id=occ.user_id,
        channel=channels[-1].value,
        attempt_number=occ.attempt_count,
        status=NotificationStatus.DLQ,
        provider_name="dlq",
        idempotency_key=f"occ:{occ.id}:dlq",
        payload=dlq_record,
        error_code="ALL_CHANNELS_EXHAUSTED",
        error_message=occ.last_error,
    )
    await db.commit()

    if inserted_dlq:
        await _push_to_dlq(
            redis,
            settings.notification_dlq_redis_key,
            dlq_record,
            dlq_enqueue_fn=dlq_enqueue_fn,
        )

    logger.error("Occurrence moved to DLQ: %s", json.dumps(asdict(NotificationOutcome(status="dlq", dlq_payload=dlq_record)), default=str))
    return NotificationOutcome(
        status="dlq",
        attempt_number=occ.attempt_count,
        dlq_payload=dlq_record,
    )
