import base64
import json
import uuid
from datetime import date, datetime, timezone
from typing import Literal

from app.core.errors import BadRequestProblem


def encode_cursor(sort_value: datetime | date, record_id: uuid.UUID) -> str:
    if isinstance(sort_value, datetime):
        if sort_value.tzinfo is None:
            sort_value = sort_value.replace(tzinfo=timezone.utc)
        else:
            sort_value = sort_value.astimezone(timezone.utc)
    payload = {"v": sort_value.isoformat(), "id": str(record_id)}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(
    cursor: str,
    expected_type: Literal["datetime", "date"] = "datetime",
) -> tuple[datetime | date, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        data = json.loads(decoded)
        raw_val = data["v"]
        raw_id = data["id"]
        record_id = uuid.UUID(raw_id)
        if expected_type == "datetime":
            dt = datetime.fromisoformat(raw_val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc), record_id
        return date.fromisoformat(raw_val), record_id
    except Exception as exc:
        raise BadRequestProblem("Invalid pagination cursor.") from exc
