from fastapi import APIRouter

from app.api.v1.occurrences import router as occurrences_router
from app.api.v1.reminders import router as reminders_router

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(reminders_router)
api_v1_router.include_router(occurrences_router)
