from celery import Celery
from celery.schedules import crontab
from kombu import Queue

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery(
    "payreminder",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=["app.workers.tasks"],
)

celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    task_default_queue="default",
    task_queues=(
        Queue("default"),
        Queue("notifications"),
        Queue("dlq"),
    ),
    task_routes={
        "payreminder.send_notification": {"queue": "notifications"},
        "payreminder.handle_dlq": {"queue": "dlq"},
    },
    beat_schedule={
        "daily-occurrence-generator": {
            "task": "payreminder.generate_occurrences",
            "schedule": crontab(hour=0, minute=5),
            "options": {"queue": "default"},
        },
        "per-minute-occurrence-dispatcher": {
            "task": "payreminder.dispatch_due_occurrences",
            "schedule": 60.0,
            "options": {"queue": "default"},
        },
    },
)
