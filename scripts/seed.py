"""Idempotent database seed script for PayReminder."""

import asyncio
import uuid
from datetime import date, time
from decimal import Decimal

from sqlalchemy import select

from app.core.database import AsyncSessionFactory, engine
from app.models.reminder import Reminder, ReminderCadence, ReminderCategory
from app.models.user import User
from app.services.generator_service import generate_occurrences

SEED_USERS = [
    {
        "id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "email": "alice@example.com",
        "full_name": "Alice Mercer",
        "phone_e164": "+14155550101",
        "whatsapp_number": "+14155550101",
        "push_token": "fcm_alice_device_token_001",
        "timezone": "America/New_York",
        "preferred_channels": ["push", "whatsapp", "sms"],
    },
    {
        "id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "email": "raj@example.com",
        "full_name": "Rajesh Patel",
        "phone_e164": "+919820011223",
        "whatsapp_number": "+919820011223",
        "push_token": "fcm_raj_device_token_002",
        "timezone": "Asia/Kolkata",
        "preferred_channels": ["whatsapp", "push", "sms"],
    },
    {
        "id": uuid.UUID("33333333-3333-3333-3333-333333333333"),
        "email": "claire@example.com",
        "full_name": "Claire Bennett",
        "phone_e164": "+447700900123",
        "whatsapp_number": None,
        "push_token": "apns_claire_device_token_003",
        "timezone": "Europe/London",
        "preferred_channels": ["push", "sms"],
    },
]

SEED_REMINDERS = [
    {
        "id": uuid.UUID("aaaa1111-1111-1111-1111-111111111111"),
        "user_id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "title": "Apartment Rent",
        "category": ReminderCategory.BILL.value,
        "description": "Monthly lease payment to Skyline Properties",
        "payee": "Skyline Properties LLC",
        "amount": Decimal("2450.00"),
        "currency": "USD",
        "cadence": ReminderCadence.MONTHLY.value,
        "due_day": 31,
        "due_time": time(9, 0),
        "remind_days_before": 2,
        "escalate": True,
        "timezone": "America/New_York",
        "channels": ["push", "whatsapp", "sms"],
        "start_date": date(2026, 1, 1),
    },
    {
        "id": uuid.UUID("aaaa2222-2222-2222-2222-222222222222"),
        "user_id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "title": "Fiber Internet",
        "category": ReminderCategory.BILL.value,
        "description": "Gigabit home internet autopay check",
        "payee": "Sonic Fiber",
        "amount": Decimal("79.99"),
        "currency": "USD",
        "cadence": ReminderCadence.MONTHLY.value,
        "due_day": 15,
        "due_time": time(10, 30),
        "remind_days_before": 1,
        "escalate": True,
        "timezone": "America/New_York",
        "channels": ["push", "sms"],
        "start_date": date(2026, 1, 15),
    },
    {
        "id": uuid.UUID("bbbb1111-1111-1111-1111-111111111111"),
        "user_id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "title": "Cook Salary",
        "category": ReminderCategory.SALARY.value,
        "description": "Monthly salary payout on the 1st",
        "payee": "Ramesh Kumar",
        "amount": Decimal("8000.00"),
        "currency": "INR",
        "cadence": ReminderCadence.MONTHLY.value,
        "due_day": 1,
        "due_time": time(9, 30),
        "remind_days_before": 3,
        "escalate": True,
        "timezone": "Asia/Kolkata",
        "channels": ["push", "whatsapp", "sms"],
        "start_date": date(2026, 1, 1),
    },
    {
        "id": uuid.UUID("cccc1111-1111-1111-1111-111111111111"),
        "user_id": uuid.UUID("33333333-3333-3333-3333-333333333333"),
        "title": "Council Tax",
        "category": ReminderCategory.BILL.value,
        "description": "Quarterly council tax installment",
        "payee": "Camden Council",
        "amount": Decimal("420.50"),
        "currency": "GBP",
        "cadence": ReminderCadence.QUARTERLY.value,
        "due_day": 28,
        "due_time": time(8, 30),
        "remind_days_before": 2,
        "escalate": True,
        "timezone": "Europe/London",
        "channels": ["push", "sms"],
        "start_date": date(2026, 1, 28),
    },
]


async def seed() -> None:
    async with AsyncSessionFactory() as db:
        for user_data in SEED_USERS:
            existing = await db.scalar(select(User).where(User.id == user_data["id"]))
            if existing is None:
                db.add(User(**user_data))

        await db.flush()

        for rem_data in SEED_REMINDERS:
            existing = await db.scalar(select(Reminder).where(Reminder.id == rem_data["id"]))
            if existing is None:
                db.add(Reminder(**rem_data))

        await db.commit()

        result = await generate_occurrences(db)
        print(
            f"Seed complete. Scanned {result.scanned_reminders} reminders, "
            f"created {result.created_occurrences} occurrences "
            f"({result.window_start} -> {result.window_end})."
        )

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())
