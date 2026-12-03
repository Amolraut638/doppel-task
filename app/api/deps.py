import uuid

from fastapi import Depends, Header
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import BadRequestProblem, NotFoundProblem
from app.core.redis import get_redis
from app.models.user import User


async def get_current_user_id(
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    db: AsyncSession = Depends(get_db),
) -> uuid.UUID:
    if not x_user_id:
        raise BadRequestProblem("Missing required 'X-User-Id' header.")
    try:
        user_id = uuid.UUID(x_user_id)
    except ValueError as exc:
        raise BadRequestProblem("Header 'X-User-Id' must be a valid UUID.") from exc

    user = await db.scalar(
        select(User).where(User.id == user_id, User.is_active.is_(True))
    )
    if user is None:
        raise NotFoundProblem(f"Active user '{user_id}' was not found.")
    return user.id


async def get_redis_dep(redis: AsyncRedis = Depends(get_redis)) -> AsyncRedis:
    return redis
