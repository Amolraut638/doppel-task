import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id, get_redis_dep
from app.core.database import get_db
from app.models.reminder import ReminderCategory
from app.schemas.common import CursorPage
from app.schemas.reminder import ReminderCreate, ReminderRead, ReminderUpdate
from app.services.idempotency import IdempotencyService
from app.services.reminder_service import ReminderService

router = APIRouter(prefix="/reminders", tags=["Reminders"])


@router.post(
    "",
    response_model=ReminderRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_reminder(
    payload: ReminderCreate,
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
        reminder = await ReminderService.create_reminder(db, user_id, payload)
        read_model = ReminderRead.model_validate(reminder)
        body = jsonable_encoder(read_model)

        if idempotency_key:
            await idem_service.complete(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
                payload=raw_body,
                status_code=status.HTTP_201_CREATED,
                response_body=body,
            )

        return JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content=body,
            headers={"ETag": f'"{reminder.version}"'},
        )
    except Exception:
        if idempotency_key:
            await idem_service.abort(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
            )
        raise


@router.get("", response_model=CursorPage[ReminderRead])
async def list_reminders(
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None),
    is_paused: bool | None = Query(default=None),
    category: ReminderCategory | None = Query(default=None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> CursorPage[ReminderRead]:
    return await ReminderService.list_reminders(
        db,
        user_id,
        limit=limit,
        cursor=cursor,
        is_paused=is_paused,
        category=category,
    )


@router.get("/{reminder_id}", response_model=ReminderRead)
async def get_reminder(
    reminder_id: uuid.UUID,
    response: Response,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> ReminderRead:
    reminder = await ReminderService.get_reminder(db, user_id, reminder_id)
    response.headers["ETag"] = f'"{reminder.version}"'
    return ReminderRead.model_validate(reminder)


@router.patch("/{reminder_id}", response_model=ReminderRead)
async def update_reminder(
    reminder_id: uuid.UUID,
    payload: ReminderUpdate,
    request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    redis: AsyncRedis = Depends(get_redis_dep),
) -> Response:
    raw_body = {"if_match": if_match, **payload.model_dump(mode="json", exclude_unset=True)}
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
        reminder = await ReminderService.update_reminder(
            db,
            user_id,
            reminder_id,
            payload,
            if_match=if_match,
        )
        body = jsonable_encoder(ReminderRead.model_validate(reminder))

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

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=body,
            headers={"ETag": f'"{reminder.version}"'},
        )
    except Exception:
        if idempotency_key:
            await idem_service.abort(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
            )
        raise


@router.delete("/{reminder_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_reminder(
    reminder_id: uuid.UUID,
    request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    redis: AsyncRedis = Depends(get_redis_dep),
) -> Response:
    raw_body = {"if_match": if_match, "reminder_id": str(reminder_id)}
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
            return Response(
                status_code=cached.status_code,
                headers={"Idempotency-Replayed": "true"},
            )

    try:
        await ReminderService.soft_delete_reminder(
            db,
            user_id,
            reminder_id,
            if_match=if_match,
        )
        if idempotency_key:
            await idem_service.complete(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
                payload=raw_body,
                status_code=status.HTTP_204_NO_CONTENT,
                response_body=None,
            )
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except Exception:
        if idempotency_key:
            await idem_service.abort(
                user_id=user_id,
                method=request.method,
                path=request.url.path,
                idempotency_key=idempotency_key,
            )
        raise
