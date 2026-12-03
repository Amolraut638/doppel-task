"""Tests for the daily occurrence generator (Feb, day 31 clamping, DST/timezone, burst jitter, idempotency)."""

import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Reminder, ReminderCadence, ReminderOccurrence, User
from app.services.generator_service import (
    clamp_day_to_month,
    compute_burst_jitter_minutes,
    generate_occurrences,
    resolve_local_datetime_to_utc,
)


def test_clamp_day_31_across_months() -> None:
    assert clamp_day_to_month(2025, 1, 31) == date(2025, 1, 31)
    assert clamp_day_to_month(2025, 2, 31) == date(2025, 2, 28)
    assert clamp_day_to_month(2024, 2, 31) == date(2024, 2, 29)
    assert clamp_day_to_month(2028, 2, 31) == date(2028, 2, 29)
    assert clamp_day_to_month(2025, 4, 31) == date(2025, 4, 30)


def test_burst_smoothing_jitter_on_first_to_fifth() -> None:
    jitters = [
        compute_burst_jitter_minutes(uuid.uuid4(), date(2026, 3, day), max_jitter_minutes=30)
        for day in range(1, 6)
        for _ in range(10)
    ]
    assert all(0 <= j <= 30 for j in jitters)
    assert len(set(jitters)) > 1
    assert compute_burst_jitter_minutes(uuid.uuid4(), date(2026, 3, 6), max_jitter_minutes=30) == 0


def test_dst_spring_forward_and_fall_back_resolution() -> None:
    spring_utc = resolve_local_datetime_to_utc(
        date(2026, 3, 8), time(2, 30), "America/New_York"
    )
    assert spring_utc == datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)
    assert spring_utc.astimezone(ZoneInfo("America/New_York")).hour == 3

    fall_utc = resolve_local_datetime_to_utc(
        date(2026, 11, 1), time(1, 30), "America/New_York"
    )
    assert fall_utc == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_generator_clamps_day_31_in_non_leap_and_leap_february(
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    reminder = Reminder(
        user_id=sample_user.id,
        title="End of Month Rent",
        amount=Decimal("2000.00"),
        currency="USD",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=31,
        due_time=time(9, 0),
        remind_days_before=0,
        timezone="UTC",
        channels=["push"],
        start_date=date(2024, 1, 1),
    )
    db_session.add(reminder)
    await db_session.commit()

    res_non_leap = await generate_occurrences(
        db_session,
        reference_utc=datetime(2025, 1, 25, 0, 5, tzinfo=timezone.utc),
        horizon_days=35,
    )
    assert res_non_leap.created_occurrences == 2

    res_leap = await generate_occurrences(
        db_session,
        reference_utc=datetime(2024, 1, 26, 0, 5, tzinfo=timezone.utc),
        horizon_days=35,
    )
    assert res_leap.created_occurrences == 2

    rows = list(
        (
            await db_session.scalars(
                select(ReminderOccurrence)
                .where(ReminderOccurrence.reminder_id == reminder.id)
                .order_by(ReminderOccurrence.due_date.asc())
            )
        ).all()
    )
    due_dates = [r.due_date for r in rows]
    assert due_dates == [
        date(2024, 1, 31),
        date(2024, 2, 29),
        date(2025, 1, 31),
        date(2025, 2, 28),
    ]


@pytest.mark.asyncio
async def test_generator_is_idempotent_on_reruns(
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    reminder = Reminder(
        user_id=sample_user.id,
        title="Weekly Saver",
        amount=Decimal("50.00"),
        currency="USD",
        cadence=ReminderCadence.WEEKLY.value,
        due_day=1,
        due_time=time(8, 0),
        remind_days_before=0,
        timezone="UTC",
        channels=["push"],
        start_date=date(2026, 1, 1),
    )
    db_session.add(reminder)
    await db_session.commit()

    ref = datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc)
    first_run = await generate_occurrences(db_session, reference_utc=ref, horizon_days=35)
    second_run = await generate_occurrences(db_session, reference_utc=ref, horizon_days=35)

    assert first_run.created_occurrences == 6
    assert second_run.created_occurrences == 0


@pytest.mark.asyncio
async def test_generator_timezone_and_dst_transition_across_35_days(
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    ny_reminder = Reminder(
        user_id=sample_user.id,
        title="NY DST Boundary",
        amount=Decimal("125.00"),
        currency="USD",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=8,
        due_time=time(2, 30),
        remind_days_before=0,
        timezone="America/New_York",
        channels=["push"],
        start_date=date(2026, 2, 1),
    )
    ist_reminder = Reminder(
        user_id=sample_user.id,
        title="IST Morning Bill",
        amount=Decimal("500.00"),
        currency="INR",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=10,
        due_time=time(9, 0),
        remind_days_before=1,
        timezone="Asia/Kolkata",
        channels=["whatsapp"],
        start_date=date(2026, 2, 1),
    )
    paused_reminder = Reminder(
        user_id=sample_user.id,
        title="Paused Bill",
        amount=Decimal("10.00"),
        currency="USD",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=10,
        due_time=time(9, 0),
        remind_days_before=0,
        timezone="UTC",
        channels=["push"],
        start_date=date(2026, 2, 1),
        is_paused=True,
    )
    db_session.add_all([ny_reminder, ist_reminder, paused_reminder])
    await db_session.commit()

    res = await generate_occurrences(
        db_session,
        reference_utc=datetime(2026, 3, 1, 0, 5, tzinfo=timezone.utc),
        horizon_days=35,
        apply_burst_jitter=False,
    )
    assert res.created_occurrences == 2

    ny_occ = await db_session.scalar(
        select(ReminderOccurrence).where(ReminderOccurrence.reminder_id == ny_reminder.id)
    )
    assert ny_occ is not None
    assert ny_occ.due_date == date(2026, 3, 8)
    assert ny_occ.period == "2026-03"
    ny_sched = (
        ny_occ.scheduled_at.replace(tzinfo=timezone.utc)
        if ny_occ.scheduled_at.tzinfo is None
        else ny_occ.scheduled_at
    )
    assert ny_sched == datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)

    ist_occ = await db_session.scalar(
        select(ReminderOccurrence).where(ReminderOccurrence.reminder_id == ist_reminder.id)
    )
    assert ist_occ is not None
    assert ist_occ.due_date == date(2026, 3, 10)
    ist_sched = (
        ist_occ.scheduled_at.replace(tzinfo=timezone.utc)
        if ist_occ.scheduled_at.tzinfo is None
        else ist_occ.scheduled_at
    )
    assert ist_sched == datetime(2026, 3, 9, 3, 30, tzinfo=timezone.utc)
