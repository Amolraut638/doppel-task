"""Tests for the per-minute dispatcher (SELECT FOR UPDATE SKIP LOCKED, concurrency, stale queued rescue)."""

import asyncio
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import OccurrenceStatus, Reminder, ReminderCadence, ReminderOccurrence, User
from app.services.dispatcher_service import (
    build_dispatch_select_query,
    dispatch_due_occurrences,
)


def test_dispatcher_sql_uses_select_for_update_skip_locked() -> None:
    now = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
    stmt = build_dispatch_select_query(now, batch_size=50)
    compiled = str(
        stmt.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "FOR UPDATE" in compiled.upper()
    assert "SKIP LOCKED" in compiled.upper()


@pytest.mark.asyncio
async def test_two_concurrent_dispatchers_never_double_send(
    session_factory: async_sessionmaker[AsyncSession],
    sample_user: User,
) -> None:
    now = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)

    async with session_factory() as setup_db:
        reminder = Reminder(
            user_id=sample_user.id,
            title="Concurrent Dispatch Test",
            amount=Decimal("99.00"),
            currency="USD",
            cadence=ReminderCadence.MONTHLY.value,
            due_day=1,
            due_time=time(9, 0),
            timezone="UTC",
            channels=["push"],
            start_date=date(2026, 1, 1),
        )
        setup_db.add(reminder)
        await setup_db.flush()

        total_due = 24
        due_occurrences = [
            ReminderOccurrence(
                id=uuid.uuid4(),
                reminder_id=reminder.id,
                user_id=sample_user.id,
                period=(date(2026, 4, 1) + timedelta(days=i)).strftime("%Y-%m"),
                due_date=date(2026, 4, 1) + timedelta(days=i),
                due_at=now - timedelta(minutes=5),
                scheduled_at=now - timedelta(minutes=5),
                amount=Decimal("99.00"),
                currency="USD",
                status=OccurrenceStatus.PENDING.value,
            )
            for i in range(total_due)
        ]
        future_occ = ReminderOccurrence(
            id=uuid.uuid4(),
            reminder_id=reminder.id,
            user_id=sample_user.id,
            period="2026-05",
            due_date=date(2026, 5, 1),
            due_at=now + timedelta(hours=1),
            scheduled_at=now + timedelta(hours=1),
            amount=Decimal("99.00"),
            currency="USD",
            status=OccurrenceStatus.PENDING.value,
        )
        paid_occ = ReminderOccurrence(
            id=uuid.uuid4(),
            reminder_id=reminder.id,
            user_id=sample_user.id,
            period="2026-03",
            due_date=date(2026, 3, 1),
            due_at=now - timedelta(days=30),
            scheduled_at=now - timedelta(days=30),
            amount=Decimal("99.00"),
            currency="USD",
            status=OccurrenceStatus.PAID.value,
            paid_at=now - timedelta(days=30),
        )
        setup_db.add_all([*due_occurrences, future_occ, paid_occ])
        await setup_db.commit()

    worker1_enqueued: list[uuid.UUID] = []
    worker2_enqueued: list[uuid.UUID] = []

    async def run_worker(bucket: list[uuid.UUID]):
        async with session_factory() as db:
            return await dispatch_due_occurrences(
                db,
                enqueue_fn=bucket.append,
                reference_utc=now,
                batch_size=15,
            )

    r1_a, r1_b = await asyncio.gather(
        run_worker(worker1_enqueued),
        run_worker(worker2_enqueued),
    )
    r2_a, r2_b = await asyncio.gather(
        run_worker(worker1_enqueued),
        run_worker(worker2_enqueued),
    )

    all_enqueued = worker1_enqueued + worker2_enqueued
    assert len(all_enqueued) == total_due
    assert len(set(all_enqueued)) == total_due, "Duplicate enqueue detected across concurrent workers!"
    assert (r1_a.enqueued_count + r1_b.enqueued_count + r2_a.enqueued_count + r2_b.enqueued_count) == total_due

    async with session_factory() as verify_db:
        queued_rows = list(
            (
                await verify_db.scalars(
                    select(ReminderOccurrence).where(
                        ReminderOccurrence.status == OccurrenceStatus.QUEUED.value
                    )
                )
            ).all()
        )
        assert len(queued_rows) == total_due
        assert {row.id for row in queued_rows} == set(all_enqueued)


@pytest.mark.asyncio
async def test_dispatcher_rescues_stale_queued_occurrences(
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    now = datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc)
    reminder = Reminder(
        user_id=sample_user.id,
        title="Crash Recovery Bill",
        amount=Decimal("50.00"),
        currency="USD",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=10,
        due_time=time(9, 0),
        timezone="UTC",
        channels=["push"],
        start_date=date(2026, 1, 1),
    )
    db_session.add(reminder)
    await db_session.flush()

    stale_occ = ReminderOccurrence(
        reminder_id=reminder.id,
        user_id=sample_user.id,
        period="2026-04",
        due_date=date(2026, 4, 10),
        due_at=now - timedelta(hours=1),
        scheduled_at=now - timedelta(hours=1),
        amount=Decimal("50.00"),
        currency="USD",
        status=OccurrenceStatus.QUEUED.value,
        queued_at=now - timedelta(minutes=10),  # stuck > 5m
    )
    db_session.add(stale_occ)
    await db_session.commit()

    enqueued: list[uuid.UUID] = []
    res = await dispatch_due_occurrences(
        db_session,
        enqueue_fn=enqueued.append,
        reference_utc=now,
        stale_minutes=5,
    )
    assert res.rescued_count == 1
    assert enqueued == [stale_occ.id]
