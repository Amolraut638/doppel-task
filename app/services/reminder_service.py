import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    BadRequestProblem,
    NotFoundProblem,
    OptimisticLockProblem,
    UnprocessableProblem,
)
from app.models.base import utc_now
from app.models.occurrence import OccurrenceStatus, ReminderOccurrence
from app.models.reminder import Reminder
from app.schemas.common import CursorPage
from app.schemas.reminder import ReminderCreate, ReminderRead, ReminderUpdate
from app.services.pagination import decode_cursor, encode_cursor


def _parse_if_match(if_match: str | None) -> int | None:
    if if_match is None:
        return None
    cleaned = if_match.strip()
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip()
    cleaned = cleaned.strip('"').strip("'")
    try:
        parsed = int(cleaned)
    except ValueError as exc:
        raise BadRequestProblem("If-Match header must be an integer version ETag.") from exc
    if parsed < 1:
        raise BadRequestProblem("If-Match version must be >= 1.")
    return parsed


class ReminderService:
    """CRUD service for reminders with soft delete, optimistic locking, and cursor pagination."""

    @staticmethod
    async def create_reminder(
        db: AsyncSession,
        user_id: uuid.UUID,
        data: ReminderCreate,
    ) -> Reminder:
        reminder = Reminder(
            user_id=user_id,
            title=data.title,
            description=data.description,
            payee=data.payee,
            amount=data.amount,
            currency=data.currency,
            cadence=data.cadence.value,
            due_day=data.due_day,
            due_time=data.due_time,
            remind_days_before=data.remind_days_before,
            timezone=data.timezone,
            channels=[ch.value for ch in data.channels],
            start_date=data.start_date,
            end_date=data.end_date,
            is_paused=data.is_paused,
            version=1,
        )
        db.add(reminder)
        await db.commit()
        await db.refresh(reminder)
        return reminder

    @staticmethod
    async def get_reminder(
        db: AsyncSession,
        user_id: uuid.UUID,
        reminder_id: uuid.UUID,
    ) -> Reminder:
        stmt = select(Reminder).where(
            Reminder.id == reminder_id,
            Reminder.user_id == user_id,
            Reminder.deleted_at.is_(None),
        )
        reminder = await db.scalar(stmt)
        if reminder is None:
            raise NotFoundProblem(f"Reminder '{reminder_id}' was not found.")
        return reminder

    @staticmethod
    async def list_reminders(
        db: AsyncSession,
        user_id: uuid.UUID,
        *,
        limit: int = 20,
        cursor: str | None = None,
        is_paused: bool | None = None,
    ) -> CursorPage[ReminderRead]:
        stmt = select(Reminder).where(
            Reminder.user_id == user_id,
            Reminder.deleted_at.is_(None),
        )
        if is_paused is not None:
            stmt = stmt.where(Reminder.is_paused == is_paused)

        if cursor is not None:
            cursor_dt, cursor_id = decode_cursor(cursor, expected_type="datetime")
            assert isinstance(cursor_dt, datetime)
            stmt = stmt.where(
                or_(
                    Reminder.created_at < cursor_dt,
                    and_(Reminder.created_at == cursor_dt, Reminder.id < cursor_id),
                )
            )

        stmt = stmt.order_by(Reminder.created_at.desc(), Reminder.id.desc()).limit(limit + 1)
        rows = list((await db.scalars(stmt)).all())
        has_more = len(rows) > limit
        page_rows = rows[:limit]

        next_cursor: str | None = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = encode_cursor(last.created_at, last.id)

        return CursorPage[ReminderRead](
            items=[ReminderRead.model_validate(r) for r in page_rows],
            next_cursor=next_cursor,
            has_more=has_more,
            limit=limit,
        )

    @staticmethod
    async def update_reminder(
        db: AsyncSession,
        user_id: uuid.UUID,
        reminder_id: uuid.UUID,
        data: ReminderUpdate,
        *,
        if_match: str | None = None,
    ) -> Reminder:
        header_version = _parse_if_match(if_match)
        if header_version is not None and data.version is not None:
            if header_version != data.version:
                raise BadRequestProblem(
                    "If-Match header version does not match request body 'version'."
                )
        expected_version = header_version if header_version is not None else data.version
        if expected_version is None:
            raise BadRequestProblem(
                "Optimistic locking requires 'version' in the body or an 'If-Match' header."
            )

        current = await ReminderService.get_reminder(db, user_id, reminder_id)

        updates = data.model_dump(exclude_unset=True, exclude={"version"})
        if "cadence" in updates and updates["cadence"] is not None:
            updates["cadence"] = updates["cadence"].value
        if "channels" in updates and updates["channels"] is not None:
            updates["channels"] = [ch.value for ch in updates["channels"]]

        effective_start = updates.get("start_date", current.start_date)
        effective_end = updates.get("end_date", current.end_date)
        if effective_end is not None and effective_end < effective_start:
            raise UnprocessableProblem("end_date must be on or after start_date.")

        if not updates:
            if current.version != expected_version:
                raise OptimisticLockProblem(
                    f"Version conflict for reminder '{reminder_id}': "
                    f"expected {expected_version}, current is {current.version}."
                )
            return current

        now = utc_now()
        updates["version"] = Reminder.version + 1
        updates["updated_at"] = now

        stmt = (
            update(Reminder)
            .where(
                Reminder.id == reminder_id,
                Reminder.user_id == user_id,
                Reminder.deleted_at.is_(None),
                Reminder.version == expected_version,
            )
            .values(**updates)
        )
        result = await db.execute(stmt)
        if result.rowcount == 0:
            await db.rollback()
            fresh = await db.scalar(
                select(Reminder).where(
                    Reminder.id == reminder_id,
                    Reminder.user_id == user_id,
                    Reminder.deleted_at.is_(None),
                )
            )
            if fresh is None:
                raise NotFoundProblem(f"Reminder '{reminder_id}' was not found.")
            raise OptimisticLockProblem(
                f"Version conflict for reminder '{reminder_id}': "
                f"expected {expected_version}, current is {fresh.version}."
            )

        await db.commit()
        return await ReminderService.get_reminder(db, user_id, reminder_id)

    @staticmethod
    async def soft_delete_reminder(
        db: AsyncSession,
        user_id: uuid.UUID,
        reminder_id: uuid.UUID,
        *,
        if_match: str | None = None,
    ) -> None:
        expected_version = _parse_if_match(if_match)
        now = datetime.now(timezone.utc)

        conditions = [
            Reminder.id == reminder_id,
            Reminder.user_id == user_id,
            Reminder.deleted_at.is_(None),
        ]
        if expected_version is not None:
            conditions.append(Reminder.version == expected_version)

        stmt = (
            update(Reminder)
            .where(*conditions)
            .values(
                deleted_at=now,
                version=Reminder.version + 1,
                updated_at=now,
            )
        )
        result = await db.execute(stmt)
        if result.rowcount == 0:
            await db.rollback()
            fresh = await db.scalar(
                select(Reminder).where(
                    Reminder.id == reminder_id,
                    Reminder.user_id == user_id,
                    Reminder.deleted_at.is_(None),
                )
            )
            if fresh is None:
                raise NotFoundProblem(f"Reminder '{reminder_id}' was not found.")
            raise OptimisticLockProblem(
                f"Version conflict for reminder '{reminder_id}': "
                f"expected {expected_version}, current is {fresh.version}."
            )

        await db.execute(
            update(ReminderOccurrence)
            .where(
                ReminderOccurrence.reminder_id == reminder_id,
                ReminderOccurrence.status.in_(
                    [OccurrenceStatus.PENDING.value, OccurrenceStatus.SNOOZED.value]
                ),
            )
            .values(status=OccurrenceStatus.SKIPPED.value, updated_at=now)
        )
        await db.commit()
