import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import Select, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.base import utc_now
from app.models.occurrence import OccurrenceStatus, ReminderOccurrence
from app.models.reminder import Reminder


@dataclass(slots=True)
class DispatchResult:
    claimed_ids: list[uuid.UUID]
    enqueued_count: int


def build_dispatch_select_query(now: datetime, batch_size: int) -> Select[tuple[uuid.UUID]]:
    """
    Build the SELECT ... FOR UPDATE SKIP LOCKED query for claiming due occurrences.
    """
    return (
        select(ReminderOccurrence.id)
        .join(Reminder, Reminder.id == ReminderOccurrence.reminder_id)
        .where(
            Reminder.deleted_at.is_(None),
            Reminder.is_paused.is_(False),
            ReminderOccurrence.status.in_(
                [OccurrenceStatus.PENDING.value, OccurrenceStatus.SNOOZED.value]
            ),
            ReminderOccurrence.scheduled_at <= now,
        )
        .order_by(ReminderOccurrence.scheduled_at.asc(), ReminderOccurrence.id.asc())
        .limit(batch_size)
        .with_for_update(of=ReminderOccurrence, skip_locked=True)
    )


async def dispatch_due_occurrences(
    db: AsyncSession,
    *,
    enqueue_fn: Callable[[uuid.UUID], object],
    reference_utc: datetime | None = None,
    batch_size: int | None = None,
) -> DispatchResult:
    """
    Claim due occurrences using SELECT FOR UPDATE SKIP LOCKED, mark them 'queued',
    commit the transaction, and then enqueue each occurrence to Celery.
    """
    settings = get_settings()
    now = reference_utc or utc_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    limit = batch_size if batch_size is not None else settings.dispatcher_batch_size
    dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"

    # For SQLite in local/unit tests, acquire a write lock up-front when not already in txn
    # so concurrent test workers serialize cleanly without SQLITE_BUSY errors.
    if dialect_name == "sqlite" and not db.in_transaction():
        await db.execute(text("BEGIN IMMEDIATE"))

    select_stmt = build_dispatch_select_query(now, limit)
    candidate_ids = list((await db.scalars(select_stmt)).all())

    if not candidate_ids:
        await db.rollback()
        return DispatchResult(claimed_ids=[], enqueued_count=0)

    claim_stmt = (
        update(ReminderOccurrence)
        .where(
            ReminderOccurrence.id.in_(candidate_ids),
            ReminderOccurrence.status.in_(
                [OccurrenceStatus.PENDING.value, OccurrenceStatus.SNOOZED.value]
            ),
        )
        .values(
            status=OccurrenceStatus.QUEUED.value,
            queued_at=now,
            updated_at=now,
        )
        .returning(ReminderOccurrence.id)
    )
    claimed_ids = list((await db.scalars(claim_stmt)).all())
    await db.commit()

    enqueued_count = 0
    for occ_id in claimed_ids:
        enqueue_fn(occ_id)
        enqueued_count += 1

    return DispatchResult(claimed_ids=claimed_ids, enqueued_count=enqueued_count)
