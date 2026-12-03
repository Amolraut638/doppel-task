import json
import logging
import random
import time as time_module
import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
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
from app.models.occurrence import EscalationStage, OccurrenceStatus, ReminderOccurrence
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
    def __init__(
        self, providers: dict[NotificationChannel, NotificationProvider] | None = None
    ) -> None:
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


class ProviderCircuitBreaker:
    """
    Per-channel circuit breaker (Redis-backed when available, in-memory fallback).
    Trips open after `failure_threshold` consecutive failures and stays open for `cooldown_seconds`.
    """

    def __init__(
        self,
        *,
        redis: AsyncRedis | None = None,
        failure_threshold: int | None = None,
        cooldown_seconds: int | None = None,
    ) -> None:
        settings = get_settings()
        self.redis = redis
        self.failure_threshold = (
            failure_threshold
            if failure_threshold is not None
            else settings.circuit_breaker_failure_threshold
        )
        self.cooldown_seconds = (
            cooldown_seconds
            if cooldown_seconds is not None
            else settings.circuit_breaker_cooldown_seconds
        )
        self._failures: dict[str, int] = {}
        self._opened_until: dict[str, float] = {}

    async def is_open(self, channel: NotificationChannel) -> bool:
        if self.redis is not None:
            val = await self.redis.get(f"payreminder:cb:{channel.value}:open")
            return val == "1"
        until = self._opened_until.get(channel.value, 0.0)
        return time_module.monotonic() < until

    async def record_success(self, channel: NotificationChannel) -> None:
        if self.redis is not None:
            await self.redis.delete(
                f"payreminder:cb:{channel.value}:failures",
                f"payreminder:cb:{channel.value}:open",
            )
            return
        self._failures.pop(channel.value, None)
        self._opened_until.pop(channel.value, None)

    async def record_failure(self, channel: NotificationChannel) -> bool:
        if self.redis is not None:
            fail_key = f"payreminder:cb:{channel.value}:failures"
            count = await self.redis.incr(fail_key)
            await self.redis.expire(fail_key, self.cooldown_seconds * 2)
            if count >= self.failure_threshold:
                await self.redis.set(
                    f"payreminder:cb:{channel.value}:open",
                    "1",
                    ex=self.cooldown_seconds,
                )
                return True
            return False

        count = self._failures.get(channel.value, 0) + 1
        self._failures[channel.value] = count
        if count >= self.failure_threshold:
            self._opened_until[channel.value] = time_module.monotonic() + self.cooldown_seconds
            return True
        return False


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
    escalation_stage: str | None = None
    retry_instruction: RetryInstruction | None = None
    dlq_payload: dict[str, Any] | None = None


def _stage_prefix(occ: ReminderOccurrence) -> str:
    return f"occ:{occ.id}:st:{occ.escalation_stage}:n:{occ.overdue_nudges_sent}"


def _build_stage_message(occ: ReminderOccurrence, title: str) -> tuple[str, str]:
    if occ.escalation_stage == EscalationStage.LEAD.value:
        return (
            f"Upcoming Payment: {title}",
            f"Heads up: {title} ({occ.amount} {occ.currency}) is due on {occ.due_date.isoformat()}.",
        )
    if occ.escalation_stage == EscalationStage.OVERDUE.value:
        return (
            f"Overdue Payment Nudge: {title}",
            f"Overdue reminder: {title} ({occ.amount} {occ.currency}) was due on {occ.due_date.isoformat()}. Please mark paid once settled.",
        )
    return (
        f"Payment Due Today: {title}",
        f"Reminder: {title} ({occ.amount} {occ.currency}) is due on {occ.due_date.isoformat()}.",
    )


def _advance_escalation_after_delivery(
    occ: ReminderOccurrence,
    *,
    now: datetime,
    escalate: bool,
    max_overdue_nudges: int,
) -> None:
    occ.sent_at = now
    occ.last_error = None
    occ.snoozed_until = None
    occ.queued_at = None

    if not escalate:
        occ.status = OccurrenceStatus.SENT.value
        return

    if occ.escalation_stage == EscalationStage.LEAD.value:
        occ.escalation_stage = EscalationStage.DUE_DAY.value
        occ.status = OccurrenceStatus.PENDING.value
        due_at = (
            occ.due_at.replace(tzinfo=timezone.utc)
            if occ.due_at.tzinfo is None
            else occ.due_at
        )
        occ.scheduled_at = max(due_at, now + timedelta(minutes=1))
        return

    if occ.escalation_stage == EscalationStage.DUE_DAY.value:
        if max_overdue_nudges <= 0:
            occ.status = OccurrenceStatus.SENT.value
            return
        occ.escalation_stage = EscalationStage.OVERDUE.value
        occ.overdue_nudges_sent = 0
        occ.status = OccurrenceStatus.PENDING.value
        due_at = (
            occ.due_at.replace(tzinfo=timezone.utc)
            if occ.due_at.tzinfo is None
            else occ.due_at
        )
        occ.scheduled_at = max(due_at, now) + timedelta(days=1)
        return

    # OVERDUE stage
    occ.overdue_nudges_sent += 1
    if occ.overdue_nudges_sent < max_overdue_nudges:
        occ.status = OccurrenceStatus.PENDING.value
        occ.scheduled_at = now + timedelta(days=1)
    else:
        occ.status = OccurrenceStatus.SENT.value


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
    circuit_breaker: ProviderCircuitBreaker | None = None,
    redis: AsyncRedis | None = None,
    dlq_enqueue_fn: Callable[[dict[str, Any]], Any] | None = None,
    max_retries: int | None = None,
    inline_backoff_fallback: bool = False,
) -> NotificationOutcome:
    """
    Deliver a notification for `occurrence_id` with:
    - Idempotent logging (deduplicated per stage + channel + attempt)
    - Per-channel circuit breaker protection
    - Per-channel retries with exponential backoff
    - Ordered channel fallback (e.g. push -> whatsapp -> sms)
    - Multi-stage escalation (lead -> due_day -> daily overdue nudges up to 7)
    - Dead Letter Queue (DLQ) when all channels and retries fail
    """
    settings = get_settings()
    retries_allowed = settings.notification_max_retries if max_retries is None else max_retries
    providers = registry or ProviderRegistry()
    breaker = circuit_breaker or ProviderCircuitBreaker(redis=redis)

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

    reminder = occ.reminder
    user = occ.user
    if reminder.deleted_at is not None or reminder.is_paused or not user.is_active:
        occ.status = OccurrenceStatus.SKIPPED.value
        occ.updated_at = utc_now()
        await db.commit()
        return NotificationOutcome(status="skipped")

    stage_prefix = _stage_prefix(occ)
    # Idempotency guard for the current escalation stage
    stage_sent = await db.scalar(
        select(NotificationLog).where(
            NotificationLog.occurrence_id == occurrence_id,
            NotificationLog.status == NotificationStatus.SENT.value,
            NotificationLog.idempotency_key.like(f"{stage_prefix}:%"),
        )
    )
    if stage_sent is not None:
        return NotificationOutcome(
            status="skipped",
            channel=stage_sent.channel,
            escalation_stage=occ.escalation_stage,
        )

    raw_channels = reminder.channels or user.preferred_channels or ["push", "whatsapp", "sms"]
    channels = [NotificationChannel(c) for c in raw_channels]

    idx = channel_index
    att = attempt_number
    msg_title, msg_body = _build_stage_message(occ, reminder.title)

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
                idempotency_key=f"{stage_prefix}:ch:{channel.value}:att:{att}:no-recipient",
                payload={"reason": "missing_recipient", "stage": occ.escalation_stage},
                error_code="MISSING_RECIPIENT",
                error_message=f"User has no destination configured for {channel.value}.",
            )
            idx += 1
            att = 1
            continue

        if await breaker.is_open(channel):
            await _insert_idempotent_log(
                db,
                occurrence_id=occ.id,
                user_id=user.id,
                channel=channel.value,
                attempt_number=att,
                status=NotificationStatus.FAILED,
                provider_name=provider.provider_name,
                idempotency_key=f"{stage_prefix}:ch:{channel.value}:att:{att}:cb-open",
                payload={"reason": "circuit_open", "stage": occ.escalation_stage},
                error_code="CIRCUIT_OPEN",
                error_message=f"Circuit breaker open for channel {channel.value}; falling back.",
            )
            occ.last_error = f"[{channel.value}] CIRCUIT_OPEN"
            idx += 1
            att = 1
            continue

        idem_key = f"{stage_prefix}:ch:{channel.value}:att:{att}"
        existing_attempt = await db.scalar(
            select(NotificationLog).where(NotificationLog.idempotency_key == idem_key)
        )
        if existing_attempt is not None:
            if existing_attempt.status == NotificationStatus.SENT.value:
                return NotificationOutcome(
                    status="sent",
                    channel=channel.value,
                    attempt_number=att,
                    escalation_stage=occ.escalation_stage,
                )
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
            title=msg_title,
            message=msg_body,
            amount=occ.amount,
            currency=occ.currency,
            due_date=occ.due_date,
        )
        payload_dict = {
            "occurrence_id": str(payload.occurrence_id),
            "stage": occ.escalation_stage,
            "overdue_nudges_sent": occ.overdue_nudges_sent,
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
            await breaker.record_success(channel)
            delivered_stage = occ.escalation_stage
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
            _advance_escalation_after_delivery(
                occ,
                now=now,
                escalate=reminder.escalate,
                max_overdue_nudges=settings.max_overdue_nudges,
            )
            await db.commit()
            return NotificationOutcome(
                status="sent",
                channel=channel.value,
                attempt_number=att,
                escalation_stage=delivered_stage,
            )

        # Delivery failed
        await breaker.record_failure(channel)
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
                escalation_stage=occ.escalation_stage,
                retry_instruction=RetryInstruction(
                    occurrence_id=occ.id,
                    channel_index=idx,
                    next_attempt=att + 1,
                    countdown_seconds=countdown,
                    reason=occ.last_error,
                ),
            )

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
        "escalation_stage": occ.escalation_stage,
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
        idempotency_key=f"{stage_prefix}:dlq",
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

    logger.error(
        "Occurrence moved to DLQ: %s",
        json.dumps(asdict(NotificationOutcome(status="dlq", dlq_payload=dlq_record)), default=str),
    )
    return NotificationOutcome(
        status="dlq",
        attempt_number=occ.attempt_count,
        escalation_stage=occ.escalation_stage,
        dlq_payload=dlq_record,
    )
