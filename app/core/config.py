from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "PayReminder"
    app_env: str = "development"
    debug: bool = False
    log_level: str = "INFO"

    # Database
    database_url: str = (
        "postgresql+asyncpg://payreminder:payreminder@localhost:5432/payreminder"
    )
    database_pool_size: int = Field(default=20, ge=1)
    database_max_overflow: int = Field(default=10, ge=0)

    # Redis & Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    idempotency_ttl_seconds: int = Field(default=86400, ge=60)
    idempotency_lock_ttl_seconds: int = Field(default=30, ge=5)

    # Generator & Dispatcher
    generator_horizon_days: int = Field(default=35, ge=1, le=365)
    dispatcher_batch_size: int = Field(default=100, ge=1, le=5000)

    # Notification Worker
    notification_max_retries: int = Field(default=3, ge=0, le=10)
    notification_retry_base_delay_seconds: int = Field(default=30, ge=1)
    notification_retry_max_delay_seconds: int = Field(default=600, ge=1)
    notification_dlq_redis_key: str = "payreminder:dlq:notifications"
    mock_provider_failure_rate: float = Field(default=0.0, ge=0.0, le=1.0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
