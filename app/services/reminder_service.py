import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import (
    BadRequestProblem,
    ConflictProblem,
    NotFoundProblem,
    OptimisticLockProblem,
    UnprocessableProblem,
)
from app.models.base import utc_now
from app.models.occurrence import OccurrenceStatus, ReminderOccurrence
from app.models.reminder import Reminder, ReminderCategory
from app.schemas.common import CursorPage
from app.schemas.reminder import ReminderCreate, ReminderRead, ReminderUpdate
from app.services.generator_service import generate_occurrences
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
    """CRUD service for reminders with soft delete, optimistic locking, caps, and occurrence regeneration."""

    @staticmethod
    async def create_reminder(
        db: AsyncSession,
        user_id: uuid.UUID,
        data: ReminderCreate,
    ) -> Reminder:
        settings = get_settings()

        active_count = await db.scalar(
            select(func.count(Reminder.id)).where(
                Reminder.user_id == user_id,
                Reminder.deleted_at.is_(None),
            )
        )
        if (active_count or 0) >= settings.max_reminders_per_user:
            raise UnprocessableProblem(
                f"Maximum limit of {settings.max_reminders_per_user} active reminders reached.",
                code="reminder_limit_exceeded",
            )

        duplicate = await db.scalar(
            select(Reminder.id).where(
                Reminder.user_id == user_id,
                Reminder.title == data.title,
                Reminder.category == data.category.value,
                Reminder.deleted_at.is_(None),
            )
        )
        if duplicate is not None:
            raise ConflictProblem(
                f"An active reminder with title '{data.title}' in category '{data.category.value}' already exists.",
                code="duplicate_reminder",
            )

        reminder = Reminder(
            user_id=user_id,
            title=data.title,
            category=data.category.value,
            description=data.description,
            payee=data.payee,
            amount=data.amount,
            currency=data.currency,
            cadence=data.cadence.value,
            due_day=data.due_day,
            due_time=data.due_time,
            remind_days_before=data.remind_days_before,
            escalate=data.escalate,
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

        # Materialize immediate/upcoming occurrences within the 35-day horizon
        await generate_occurrences(db, reminder_ids=[reminder.id])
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
        category: ReminderCategory | None = None,
    ) -> CursorPage[ReminderRead]:
        stmt = select(Reminder).where(
            Reminder.user_id == user_id,
            Reminder.deleted_at.is_(None),
        )
        if is_paused is not None:
            stmt = stmt.where(Reminder.is_paused == is_paused)
        if category is not None:
            stmt = stmt.where(Reminder.category == category.value)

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
        if "category" in updates and updates["category"] is not None:
            updates["category"] = updates["category"].value
        if "channels" in updates and updates["channels"] is not None:
            updates["channels"] = [ch.value for ch in updates["channels"]]

        effective_start = updates.get("start_date", current.start_date)
        effective_end = updates.get("end_date", current.end_date)
        if effective_end is not None and effective_end < effective_start:
            raise UnprocessableProblem("end_date must be on or after start_date.")

        effective_title = updates.get("title", current.title)
        effective_category = updates.get("category", current.category)
        if effective_title != current.title or effective_category != current.category:
            dup = await db.scalar(
                select(Reminder.id).where(
                    Reminder.user_id == user_id,
                    Reminder.id != reminder_id,
                    Reminder.title == effective_title,
                    Reminder.category == effective_category,
                    Reminder.deleted_at.is_(None),
                )
            )
            if dup is not None:
                raise ConflictProblem(
                    f"An active reminder with title '{effective_title}' in category '{effective_category}' already exists.",
                    code="duplicate_reminder",
                )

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
        updated_reminder = await ReminderService.get_reminder(db, user_id, reminder_id)

        # Regenerate future PENDING occurrences so rule edits take effect immediately
        local_today = utc_now().astimezone(ZoneInfo(updated_reminder.timezone)).date()
        await db.execute(
            delete(ReminderOccurrence).where(
                ReminderOccurrence.reminder_id == reminder_id,
                ReminderOccurrence.status == OccurrenceStatus.PENDING.value,
                ReminderOccurrence.due_date >= local_today,
            )
        )
        await db.commit()
        await generate_occurrences(db, reminder_ids=[reminder_id])

        return updated_reminder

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
