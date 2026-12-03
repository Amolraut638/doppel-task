"""End-to-end local pipeline demo on SQLite + fakeredis (no external services required)."""

import asyncio
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import fakeredis.aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base, NotificationChannel, NotificationLog, Reminder, ReminderCadence, ReminderCategory, ReminderOccurrence, User
from app.schemas.occurrence import OccurrenceSnoozeRequest
from app.services.dispatcher_service import dispatch_due_occurrences
from app.services.generator_service import generate_occurrences
from app.services.notification_service import (
    DeliveryResult,
    NotificationPayload,
    NotificationProvider,
    ProviderRegistry,
    process_occurrence_notification,
)
from app.services.occurrence_service import OccurrenceService


class DemoPushFailProvider(NotificationProvider):
    channel = NotificationChannel.PUSH
    provider_name = "demo-fcm"

    async def send(self, payload: NotificationPayload) -> DeliveryResult:
        return DeliveryResult(
            success=False,
            provider_name=self.provider_name,
            error_code="FCM_UNAVAILABLE",
            error_message="Simulated Push outage",
            retryable=False,
        )


class DemoWhatsAppSuccessProvider(NotificationProvider):
    channel = NotificationChannel.WHATSAPP
    provider_name = "demo-whatsapp-cloud"

    async def send(self, payload: NotificationPayload) -> DeliveryResult:
        return DeliveryResult(
            success=True,
            provider_name=self.provider_name,
            provider_message_id=f"wa-{uuid.uuid4().hex[:10]}",
        )


async def run_demo() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as db:
        print("1) Creating user & 'Cook Salary' reminder (INR 8,000, due 1st, T-3 lead_days, Asia/Kolkata)...")
        user = User(
            email="demo@payreminder.dev",
            full_name="Rajesh Patel",
            phone_e164="+919820011223",
            whatsapp_number="+919820011223",
            push_token="fcm_demo_001",
            timezone="Asia/Kolkata",
        )
        db.add(user)
        await db.flush()

        reminder = Reminder(
            user_id=user.id,
            title="Cook Salary",
            category=ReminderCategory.SALARY.value,
            amount=Decimal("8000.00"),
            currency="INR",
            cadence=ReminderCadence.MONTHLY.value,
            due_day=1,
            due_time=time(9, 0),
            remind_days_before=3,
            escalate=True,
            timezone="Asia/Kolkata",
            channels=["push", "whatsapp", "sms"],
            start_date=date(2026, 2, 1),
        )
        db.add(reminder)
        await db.commit()

        print("2) Running 35-day generator (clamping, timezone -> UTC, 0-30m burst jitter)...")
        gen_res = await generate_occurrences(
            db, reference_utc=datetime(2026, 2, 20, 0, 5, tzinfo=timezone.utc)
        )
        occ = await db.scalar(select(ReminderOccurrence))
        assert occ is not None
        print(
            f"   Generated {gen_res.created_occurrences} occurrence(s): "
            f"period={occ.period}, due_date={occ.due_date}, stage={occ.escalation_stage}, "
            f"scheduled_at={occ.scheduled_at.isoformat()}"
        )

        print("3) Running dispatcher at lead time (T-3 days)...")
        enqueued: list[uuid.UUID] = []
        disp_res = await dispatch_due_occurrences(
            db,
            enqueue_fn=enqueued.append,
            reference_utc=occ.scheduled_at + timedelta(minutes=1),
        )
        print(f"   Claimed & enqueued: {disp_res.enqueued_count} occurrence(s)")

        print("4) Running notification worker (Push fails -> falls back to WhatsApp)...")
        registry = ProviderRegistry(
            {
                NotificationChannel.PUSH: DemoPushFailProvider(),
                NotificationChannel.WHATSAPP: DemoWhatsAppSuccessProvider(),
                NotificationChannel.SMS: DemoWhatsAppSuccessProvider(),
            }
        )
        outcome = await process_occurrence_notification(
            db,
            occurrence_id=enqueued[0],
            registry=registry,
            redis=redis,
            max_retries=0,
        )
        await db.refresh(occ)
        print(
            f"   Delivered stage='{outcome.escalation_stage}' via channel='{outcome.channel}'. "
            f"Next escalation stage='{occ.escalation_stage}' scheduled at {occ.scheduled_at.isoformat()}"
        )

        print("5) Snoozing occurrence by 60 minutes, then marking paid...")
        occ = await OccurrenceService.snooze(
            db, user.id, occ.id, OccurrenceSnoozeRequest(snooze_minutes=60)
        )
        print(f"   Snoozed: status={occ.status}, snooze_count={occ.snooze_count}")

        occ = await OccurrenceService.mark_paid(db, user.id, occ.id)
        logs = list((await db.scalars(select(NotificationLog))).all())
        print(f"   Marked paid: status={occ.status}, paid_at={occ.paid_at.isoformat()}")
        print(f"   Audit notification_log rows written: {len(logs)}")

    await redis.aclose()
    await engine.dispose()
    print("Demo finished successfully.")


if __name__ == "__main__":
    asyncio.run(run_demo())
