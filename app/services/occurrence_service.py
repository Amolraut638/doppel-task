import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictProblem, NotFoundProblem
from app.models.base import utc_now
from app.models.occurrence import OccurrenceStatus, ReminderOccurrence
from app.schemas.common import CursorPage
from app.schemas.occurrence import (
    OccurrenceMarkPaidRequest,
    OccurrenceRead,
    OccurrenceSnoozeRequest,
)
from app.services.pagination import decode_cursor, encode_cursor


class OccurrenceService:
    """Service for listing occurrences, marking paid, and snoozing."""

    @staticmethod
    async def get_occurrence(
        db: AsyncSession,
        user_id: uuid.UUID,
        occurrence_id: uuid.UUID,
    ) -> ReminderOccurrence:
        stmt = select(ReminderOccurrence).where(
            ReminderOccurrence.id == occurrence_id,
            ReminderOccurrence.user_id == user_id,
        )
        occ = await db.scalar(stmt)
        if occ is None:
            raise NotFoundProblem(f"Occurrence '{occurrence_id}' was not found.")
        return occ

    @staticmethod
    async def list_occurrences(
        db: AsyncSession,
        user_id: uuid.UUID,
        *,
        status: OccurrenceStatus | None = None,
        reminder_id: uuid.UUID | None = None,
        due_from: date | None = None,
        due_to: date | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> CursorPage[OccurrenceRead]:
        stmt = select(ReminderOccurrence).where(ReminderOccurrence.user_id == user_id)

        if status is not None:
            stmt = stmt.where(ReminderOccurrence.status == status.value)
        if reminder_id is not None:
            stmt = stmt.where(ReminderOccurrence.reminder_id == reminder_id)
        if due_from is not None:
            stmt = stmt.where(ReminderOccurrence.due_date >= due_from)
        if due_to is not None:
            stmt = stmt.where(ReminderOccurrence.due_date <= due_to)

        if cursor is not None:
            cursor_dt, cursor_id = decode_cursor(cursor, expected_type="datetime")
            assert isinstance(cursor_dt, datetime)
            stmt = stmt.where(
                or_(
                    ReminderOccurrence.scheduled_at > cursor_dt,
                    and_(
                        ReminderOccurrence.scheduled_at == cursor_dt,
                        ReminderOccurrence.id > cursor_id,
                    ),
                )
            )

        stmt = stmt.order_by(
            ReminderOccurrence.scheduled_at.asc(),
            ReminderOccurrence.id.asc(),
        ).limit(limit + 1)

        rows = list((await db.scalars(stmt)).all())
        has_more = len(rows) > limit
        page_rows = rows[:limit]

        next_cursor: str | None = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = encode_cursor(last.scheduled_at, last.id)

        return CursorPage[OccurrenceRead](
            items=[OccurrenceRead.model_validate(row) for row in page_rows],
            next_cursor=next_cursor,
            has_more=has_more,
            limit=limit,
        )

    @staticmethod
    async def mark_paid(
        db: AsyncSession,
        user_id: uuid.UUID,
        occurrence_id: uuid.UUID,
        request: OccurrenceMarkPaidRequest | None = None,
    ) -> ReminderOccurrence:
        occ = await OccurrenceService.get_occurrence(db, user_id, occurrence_id)

        if occ.status == OccurrenceStatus.PAID.value:
            return occ
        if occ.status == OccurrenceStatus.SKIPPED.value:
            raise ConflictProblem("Cannot mark a skipped occurrence as paid.")

        paid_at = request.paid_at if request and request.paid_at else utc_now()
        occ.status = OccurrenceStatus.PAID.value
        occ.paid_at = paid_at
        occ.snoozed_until = None
        occ.updated_at = utc_now()

        await db.commit()
        await db.refresh(occ)
        return occ

    @staticmethod
    async def snooze(
        db: AsyncSession,
        user_id: uuid.UUID,
        occurrence_id: uuid.UUID,
        request: OccurrenceSnoozeRequest,
    ) -> ReminderOccurrence:
        occ = await OccurrenceService.get_occurrence(db, user_id, occurrence_id)

        if occ.status in {OccurrenceStatus.PAID.value, OccurrenceStatus.SKIPPED.value}:
            raise ConflictProblem(
                f"Cannot snooze an occurrence with status '{occ.status}'."
            )

        now = datetime.now(timezone.utc)
        if request.snoozed_until is not None:
            target = request.snoozed_until
        else:
            assert request.snooze_minutes is not None
            target = now + timedelta(minutes=request.snooze_minutes)

        occ.status = OccurrenceStatus.SNOOZED.value
        occ.snoozed_until = target
        occ.scheduled_at = target
        occ.queued_at = None
        occ.updated_at = now

        await db.commit()
        await db.refresh(occ)
        return occ
