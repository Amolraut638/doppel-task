from typing import Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class CursorPage(BaseModel, Generic[T]):
    """Cursor-paginated response envelope."""

    items: list[T]
    next_cursor: str | None = None
    has_more: bool = False
    limit: int = Field(ge=1, le=100)
