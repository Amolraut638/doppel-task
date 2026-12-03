import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

from redis.asyncio import Redis as AsyncRedis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.services.dispatcher_service import dispatch_due_occurrences
from app.services.generator_service import generate_occurrences
from app.services.notification_service import process_occurrence_notification
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@asynccontextmanager
async def worker_db_session():
    """Create a fresh NullPool async engine/session bound to the current task event loop."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    try:
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


@celery_app.task(name="payreminder.generate_occurrences", bind=True)
def generate_occurrences_task(self, horizon_days: int | None = None) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with worker_db_session() as db:
            res = await generate_occurrences(db, horizon_days=horizon_days)
            return {
                "scanned_reminders": res.scanned_reminders,
                "created_occurrences": res.created_occurrences,
                "window_start": res.window_start.isoformat(),
                "window_end": res.window_end.isoformat(),
            }

    return asyncio.run(_run())


@celery_app.task(name="payreminder.dispatch_due_occurrences", bind=True)
def dispatch_due_occurrences_task(self, batch_size: int | None = None) -> dict[str, Any]:
    def _enqueue(occurrence_id: uuid.UUID) -> None:
        send_notification_task.apply_async(
            kwargs={
                "occurrence_id": str(occurrence_id),
                "channel_index": 0,
                "attempt_number": 1,
            },
            queue="notifications",
        )

    async def _run() -> dict[str, Any]:
        async with worker_db_session() as db:
            res = await dispatch_due_occurrences(
                db,
                enqueue_fn=_enqueue,
                batch_size=batch_size,
            )
            return {
                "claimed_count": len(res.claimed_ids),
                "enqueued_count": res.enqueued_count,
                "claimed_ids": [str(uid) for uid in res.claimed_ids],
            }

    return asyncio.run(_run())


@celery_app.task(
    name="payreminder.send_notification",
    bind=True,
    max_retries=20,
    acks_late=True,
)
def send_notification_task(
    self,
    occurrence_id: str,
    channel_index: int = 0,
    attempt_number: int = 1,
) -> dict[str, Any]:
    settings = get_settings()

    def _enqueue_dlq(record: dict[str, Any]) -> None:
        handle_dlq_task.apply_async(kwargs={"dlq_record": record}, queue="dlq")

    async def _run():
        redis_client = AsyncRedis.from_url(
            settings.redis_url, encoding="utf-8", decode_responses=True
        )
        try:
            async with worker_db_session() as db:
                return await process_occurrence_notification(
                    db,
                    occurrence_id=uuid.UUID(occurrence_id),
                    channel_index=channel_index,
                    attempt_number=attempt_number,
                    redis=redis_client,
                    dlq_enqueue_fn=_enqueue_dlq,
                )
        finally:
            await redis_client.aclose()

    outcome = asyncio.run(_run())

    if outcome.status == "retry" and outcome.retry_instruction is not None:
        ri = outcome.retry_instruction
        raise self.retry(
            countdown=ri.countdown_seconds,
            kwargs={
                "occurrence_id": str(ri.occurrence_id),
                "channel_index": ri.channel_index,
                "attempt_number": ri.next_attempt,
            },
            exc=RuntimeError(ri.reason),
        )

    return {
        "status": outcome.status,
        "channel": outcome.channel,
        "attempt_number": outcome.attempt_number,
    }


@celery_app.task(name="payreminder.handle_dlq", bind=True)
def handle_dlq_task(self, dlq_record: dict[str, Any]) -> dict[str, Any]:
    """Dead-letter queue sink task for alerting, audit metrics, or manual replay."""
    logger.error("DLQ notification task received: %s", dlq_record)
    return {"archived": True, "occurrence_id": dlq_record.get("occurrence_id")}
