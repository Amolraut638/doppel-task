import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis as AsyncRedis

from app.core.config import get_settings
from app.core.errors import IdempotencyConflictProblem, IdempotencyInFlightProblem


@dataclass(slots=True)
class CachedIdempotentResponse:
    status_code: int
    body: Any


class IdempotencyService:
    """Redis-backed API idempotency key store with payload hash verification and in-flight lock."""

    def __init__(self, redis: AsyncRedis) -> None:
        self.redis = redis
        self.settings = get_settings()

    @staticmethod
    def compute_request_hash(payload: Any) -> str:
        canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _build_keys(
        user_id: uuid.UUID, method: str, path: str, idempotency_key: str
    ) -> tuple[str, str]:
        base = f"payreminder:idem:{user_id}:{method.upper()}:{path}:{idempotency_key}"
        return base, f"{base}:lock"

    async def begin(
        self,
        *,
        user_id: uuid.UUID,
        method: str,
        path: str,
        idempotency_key: str,
        payload: Any,
    ) -> CachedIdempotentResponse | None:
        data_key, lock_key = self._build_keys(user_id, method, path, idempotency_key)
        request_hash = self.compute_request_hash(payload)

        existing = await self.redis.get(data_key)
        if existing is not None:
            record = json.loads(existing)
            if record["request_hash"] != request_hash:
                raise IdempotencyConflictProblem(
                    "Idempotency-Key was already used with a different request payload."
                )
            return CachedIdempotentResponse(
                status_code=int(record["status_code"]),
                body=record["body"],
            )

        acquired = await self.redis.set(
            lock_key,
            "1",
            nx=True,
            ex=self.settings.idempotency_lock_ttl_seconds,
        )
        if not acquired:
            # Re-check data_key in case the concurrent request just finished
            existing = await self.redis.get(data_key)
            if existing is not None:
                record = json.loads(existing)
                if record["request_hash"] != request_hash:
                    raise IdempotencyConflictProblem(
                        "Idempotency-Key was already used with a different request payload."
                    )
                return CachedIdempotentResponse(
                    status_code=int(record["status_code"]),
                    body=record["body"],
                )
            raise IdempotencyInFlightProblem(
                "A request with this Idempotency-Key is currently being processed.",
                headers={"Retry-After": "2"},
            )

        return None

    async def complete(
        self,
        *,
        user_id: uuid.UUID,
        method: str,
        path: str,
        idempotency_key: str,
        payload: Any,
        status_code: int,
        response_body: Any,
    ) -> None:
        data_key, lock_key = self._build_keys(user_id, method, path, idempotency_key)
        request_hash = self.compute_request_hash(payload)
        record = {
            "request_hash": request_hash,
            "status_code": status_code,
            "body": response_body,
        }
        await self.redis.set(
            data_key,
            json.dumps(record, default=str),
            ex=self.settings.idempotency_ttl_seconds,
        )
        await self.redis.delete(lock_key)

    async def abort(
        self,
        *,
        user_id: uuid.UUID,
        method: str,
        path: str,
        idempotency_key: str,
    ) -> None:
        _, lock_key = self._build_keys(user_id, method, path, idempotency_key)
        await self.redis.delete(lock_key)
