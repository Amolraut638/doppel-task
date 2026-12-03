import uuid
from datetime import date

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id, get_redis_dep
from app.core.database import get_db
from app.models.occurrence import OccurrenceStatus
from app.schemas.common import CursorPage
from app.schemas.occurrence import (
    OccurrenceMarkPaidRequest,
    OccurrenceRead,
    OccurrenceSnoozeRequest,
)
from app.services.idempotency import IdempotencyService
from app.services.occurrence_service import OccurrenceService

router = APIRouter(prefix="/occurrences", tags=["Occurrences"])


@router.get("", response_model=CursorPage[OccurrenceRead])
async def list_occurrences(
    status_filter: OccurrenceStatus | None = Query(default=None, alias="status"),
    reminder_id: uuid.UUID | None = Query(default=None),
    month: str | None = Query(default=None, description="Filter by billing period YYYY-MM"),
    due_from: date | None = Query(default=None),
    due_to: date | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> CursorPage[OccurrenceRead]:
    return await OccurrenceService.list_occurrences(
        db,
        user_id,
        status=status_filter,
        reminder_id=reminder_id,
        month=month,
        due_from=due_from,
        due_to=due_to,
        limit=limit,
        cursor=cursor,
    )


@router.post("/{occurrence_id}/mark-paid", response_model=OccurrenceRead)
async def mark_occurrence_paid(
    occurrence_id: uuid.UUID,
    request: Request,
    payload: OccurrenceMarkPaidRequest | None = Body(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    redis: AsyncRedis = Depends(get_redis_dep),
) -> Response:
    raw_body = payload.model_dump(mode="json") if payload is not None else {}
    idem_service = IdempotencyService(redis)

    if idempotency_key:
        cached = await idem_service.begin(
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            idempotency_key=idempotency_key,
            payload=raw_body,
        )
        if cached is not None:
            return JSONResponse(
                status_code=cached.status_code,
                content=cached.body,
                headers={"Idempotency-Replayed": "true"},
            )

    try:
        occ = await OccurrenceService.mark_paid(db, user_id, occurrence_id, payload)
        body = jsonable_encoder(OccurrenceRead.model_validate(occ))

        if idempotency_key:
            await idem_service.complete(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
                payload=raw_body,
                status_code=status.HTTP_200_OK,
                response_body=body,
            )

        return JSONResponse(status_code=status.HTTP_200_OK, content=body)
    except Exception:
        if idempotency_key:
            await idem_service.abort(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
            )
        raise


@router.post("/{occurrence_id}/snooze", response_model=OccurrenceRead)
async def snooze_occurrence(
    occurrence_id: uuid.UUID,
    payload: OccurrenceSnoozeRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    redis: AsyncRedis = Depends(get_redis_dep),
) -> Response:
    raw_body = payload.model_dump(mode="json")
    idem_service = IdempotencyService(redis)

    if idempotency_key:
        cached = await idem_service.begin(
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            idempotency_key=idempotency_key,
            payload=raw_body,
        )
        if cached is not None:
            return JSONResponse(
                status_code=cached.status_code,
                content=cached.body,
                headers={"Idempotency-Replayed": "true"},
            )

    try:
        occ = await OccurrenceService.snooze(db, user_id, occurrence_id, payload)
        body = jsonable_encoder(OccurrenceRead.model_validate(occ))

        if idempotency_key:
            await idem_service.complete(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
                payload=raw_body,
                status_code=status.HTTP_200_OK,
                response_body=body,
            )

        return JSONResponse(status_code=status.HTTP_200_OK, content=body)
    except Exception:
        if idempotency_key:
            await idem_service.abort(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
            )
        raise
