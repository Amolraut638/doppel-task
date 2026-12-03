from collections.abc import AsyncGenerator

from redis.asyncio import Redis as AsyncRedis
from redis import Redis as SyncRedis

from app.core.config import get_settings

_async_redis_client: AsyncRedis | None = None


def get_async_redis_client() -> AsyncRedis:
    global _async_redis_client
    if _async_redis_client is None:
        settings = get_settings()
        _async_redis_client = AsyncRedis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
        )
    return _async_redis_client


async def close_async_redis_client() -> None:
    global _async_redis_client
    if _async_redis_client is not None:
        await _async_redis_client.aclose()
        _async_redis_client = None


async def get_redis() -> AsyncGenerator[AsyncRedis, None]:
    yield get_async_redis_client()


def get_sync_redis_client() -> SyncRedis:
    settings = get_settings()
    return SyncRedis.from_url(
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,
    )
