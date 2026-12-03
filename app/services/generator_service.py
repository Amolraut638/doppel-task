import calendar
import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.base import utc_now
from app.models.occurrence import EscalationStage, OccurrenceStatus, ReminderOccurrence
from app.models.reminder import Reminder, ReminderCadence


@dataclass(slots=True)
class GeneratorResult:
    scanned_reminders: int
    created_occurrences: int
    window_start: date
    window_end: date


def clamp_day_to_month(year: int, month: int, due_day: int) -> date:
    """Clamp due_day (e.g. 31) to the last calendar day of (year, month)."""
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(due_day, last_day))


def compute_burst_jitter_minutes(
    reminder_id: uuid.UUID,
    due_date: date,
    max_jitter_minutes: int = 30,
) -> int:
    """
    Smooth 1st-5th of month notification bursts by spreading scheduled_at across
    [0, max_jitter_minutes] deterministically per (reminder_id, due_date).
    """
    if max_jitter_minutes <= 0 or due_date.day > 5:
        return 0
    digest = hashlib.sha256(f"{reminder_id}:{due_date.isoformat()}".encode()).hexdigest()
    return int(digest[:8], 16) % (max_jitter_minutes + 1)


def resolve_local_datetime_to_utc(
    local_date: date,
    local_time: time,
    tz_name: str,
) -> datetime:
    """
    Convert a local wall-clock date/time in an IANA timezone to UTC.

    Handles DST edge cases deterministically:
    - Fall-back (ambiguous time): picks the first occurrence (fold=0).
    - Spring-forward (non-existent gap time): advances past the gap to the
      equivalent post-transition local instant so schedules never move backward.
    """
    tz = ZoneInfo(tz_name)
    naive = datetime.combine(local_date, local_time)
    aware = naive.replace(tzinfo=tz, fold=0)
    utc_dt = aware.astimezone(timezone.utc)
    roundtrip = utc_dt.astimezone(tz)

    if roundtrip.replace(tzinfo=None) != naive:
        return utc_dt

    return utc_dt


def compute_due_dates_in_window(
    reminder: Reminder,
    window_start: date,
    window_end: date,
) -> list[date]:
    """Return all valid due_dates for `reminder` within [window_start, window_end]."""
    effective_start = max(window_start, reminder.start_date)
    effective_end = min(window_end, reminder.end_date) if reminder.end_date else window_end
    if effective_end < effective_start:
        return []

    cadence = reminder.cadence
    results: list[date] = []

    if cadence == ReminderCadence.ONE_TIME.value:
        if effective_start <= reminder.start_date <= effective_end:
            results.append(reminder.start_date)
        return results

    if cadence in {ReminderCadence.WEEKLY.value, ReminderCadence.BIWEEKLY.value}:
        step_days = 7 if cadence == ReminderCadence.WEEKLY.value else 14
        if effective_start <= reminder.start_date:
            current = reminder.start_date
        else:
            delta_days = (effective_start - reminder.start_date).days
            steps = (delta_days + step_days - 1) // step_days
            current = reminder.start_date + timedelta(days=steps * step_days)
        while current <= effective_end:
            results.append(current)
            current += timedelta(days=step_days)
        return results

    if cadence == ReminderCadence.MONTHLY.value:
        cursor = date(effective_start.year, effective_start.month, 1)
        end_month = date(effective_end.year, effective_end.month, 1)
        while cursor <= end_month:
            candidate = clamp_day_to_month(cursor.year, cursor.month, reminder.due_day)
            if effective_start <= candidate <= effective_end:
                results.append(candidate)
            cursor = cursor + relativedelta(months=1)
        return results

    if cadence == ReminderCadence.QUARTERLY.value:
        start_months = reminder.start_date.year * 12 + (reminder.start_date.month - 1)
        cursor = date(effective_start.year, effective_start.month, 1)
        end_month = date(effective_end.year, effective_end.month, 1)
        while cursor <= end_month:
            cur_months = cursor.year * 12 + (cursor.month - 1)
            if (cur_months - start_months) % 3 == 0:
                candidate = clamp_day_to_month(cursor.year, cursor.month, reminder.due_day)
                if effective_start <= candidate <= effective_end:
                    results.append(candidate)
            cursor = cursor + relativedelta(months=1)
        return results

    if cadence == ReminderCadence.YEARLY.value:
        anchor_month = reminder.start_date.month
        for year in range(effective_start.year, effective_end.year + 1):
            candidate = clamp_day_to_month(year, anchor_month, reminder.due_day)
            if effective_start <= candidate <= effective_end:
                results.append(candidate)
        return results

    raise ValueError(f"Unsupported reminder cadence: {cadence}")


async def generate_occurrences(
    db: AsyncSession,
    *,
    reference_utc: datetime | None = None,
    horizon_days: int | None = None,
    reminder_ids: list[uuid.UUID] | None = None,
    apply_burst_jitter: bool = True,
) -> GeneratorResult:
    """
    Generate occurrences for active reminders for the next `horizon_days` (default 35).

    Idempotent via database unique constraint (reminder_id, due_date) + ON CONFLICT DO NOTHING.
    Applies 0-30 min burst-smoothing jitter for due dates on the 1st-5th of the month.
    """
    settings = get_settings()
    now_utc = reference_utc or utc_now()
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)

    horizon = horizon_days if horizon_days is not None else settings.generator_horizon_days
    global_min_date = (now_utc - timedelta(days=1)).date()
    global_max_date = (now_utc + timedelta(days=horizon + 32)).date()

    stmt = select(Reminder).where(
        Reminder.deleted_at.is_(None),
        Reminder.is_paused.is_(False),
        Reminder.start_date <= global_max_date,
        or_(Reminder.end_date.is_(None), Reminder.end_date >= global_min_date),
    )
    if reminder_ids is not None:
        if not reminder_ids:
            return GeneratorResult(
                scanned_reminders=0,
                created_occurrences=0,
                window_start=now_utc.date(),
                window_end=(now_utc + timedelta(days=horizon)).date(),
            )
        stmt = stmt.where(Reminder.id.in_(reminder_ids))

    reminders = list((await db.scalars(stmt)).all())

    rows_to_insert: list[dict] = []
    for reminder in reminders:
        tz = ZoneInfo(reminder.timezone)
        local_today = now_utc.astimezone(tz).date()
        window_start = local_today
        window_end = local_today + timedelta(days=horizon)
        due_search_end = window_end + timedelta(days=reminder.remind_days_before)

        due_dates = compute_due_dates_in_window(reminder, window_start, due_search_end)
        for d_date in due_dates:
            notify_local_date = d_date - timedelta(days=reminder.remind_days_before)
            if d_date > window_end and notify_local_date > window_end:
                continue

            jitter_mins = (
                compute_burst_jitter_minutes(
                    reminder.id,
                    d_date,
                    max_jitter_minutes=settings.burst_jitter_max_minutes,
                )
                if apply_burst_jitter
                else 0
            )
            jitter_delta = timedelta(minutes=jitter_mins)

            due_at_utc = (
                resolve_local_datetime_to_utc(d_date, reminder.due_time, reminder.timezone)
                + jitter_delta
            )
            scheduled_at_utc = (
                resolve_local_datetime_to_utc(
                    notify_local_date, reminder.due_time, reminder.timezone
                )
                + jitter_delta
            )
            initial_stage = (
                EscalationStage.LEAD.value
                if reminder.remind_days_before > 0
                else EscalationStage.DUE_DAY.value
            )

            rows_to_insert.append(
                {
                    "id": uuid.uuid4(),
                    "reminder_id": reminder.id,
                    "user_id": reminder.user_id,
                    "period": d_date.strftime("%Y-%m"),
                    "due_date": d_date,
                    "due_at": due_at_utc,
                    "scheduled_at": scheduled_at_utc,
                    "amount": reminder.amount,
                    "currency": reminder.currency,
                    "status": OccurrenceStatus.PENDING.value,
                    "escalation_stage": initial_stage,
                    "overdue_nudges_sent": 0,
                    "snooze_count": 0,
                    "attempt_count": 0,
                    "created_at": now_utc,
                    "updated_at": now_utc,
                }
            )

    created_count = 0
    if rows_to_insert:
        dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"
        chunk_size = 500
        for idx in range(0, len(rows_to_insert), chunk_size):
            chunk = rows_to_insert[idx : idx + chunk_size]
            if dialect_name == "sqlite":
                chunk_stmt = (
                    sqlite_insert(ReminderOccurrence)
                    .values(chunk)
                    .on_conflict_do_nothing(index_elements=["reminder_id", "due_date"])
                )
            else:
                chunk_stmt = (
                    pg_insert(ReminderOccurrence)
                    .values(chunk)
                    .on_conflict_do_nothing(constraint="uq_occurrence_reminder_due_date")
                )
            res = await db.execute(chunk_stmt)
            created_count += res.rowcount or 0

        await db.commit()

    return GeneratorResult(
        scanned_reminders=len(reminders),
        created_occurrences=created_count,
        window_start=now_utc.date(),
        window_end=(now_utc + timedelta(days=horizon)).date(),
    )
