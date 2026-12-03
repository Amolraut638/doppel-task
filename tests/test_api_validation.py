"""Tests for API CRUD, Pydantic validation, RFC 7807 errors, optimistic locking, soft delete, cursor pagination, and idempotency."""

import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import PROBLEM_MEDIA_TYPE
from app.models import OccurrenceStatus, Reminder, ReminderCadence, ReminderOccurrence, User


def _headers(user_id: uuid.UUID, **extra: str) -> dict[str, str]:
    headers = {"X-User-Id": str(user_id)}
    headers.update(extra)
    return headers


@pytest.mark.asyncio
async def test_api_validation_returns_rfc7807_problem_json(
    api_client: AsyncClient,
    sample_user: User,
) -> None:
    bad_payload = {
        "title": "   ",  # whitespace-only invalid
        "amount": "-10.00",  # must be > 0
        "currency": "usd",  # must be 3 uppercase ISO letters
        "due_day": 35,  # must be 1..31
        "timezone": "Mars/Olympus",  # invalid IANA zone
        "channels": [],  # must have >= 1 channel
        "start_date": "2026-05-10",
        "end_date": "2026-05-01",  # before start_date
    }

    resp = await api_client.post(
        "/api/v1/reminders",
        json=bad_payload,
        headers=_headers(sample_user.id),
    )

    assert resp.status_code == 422
    assert resp.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    body = resp.json()
    assert body["status"] == 422
    assert body["title"] == "Validation Error"
    assert body["code"] == "validation_error"
    assert body["instance"] == "/api/v1/reminders"
    assert isinstance(body["errors"], list) and len(body["errors"]) >= 5


@pytest.mark.asyncio
async def test_missing_user_header_returns_rfc7807(api_client: AsyncClient) -> None:
    resp = await api_client.get("/api/v1/reminders")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    assert resp.json()["code"] == "bad_request"


@pytest.mark.asyncio
async def test_idempotency_key_replay_and_conflict(
    api_client: AsyncClient,
    sample_user: User,
) -> None:
    payload = {
        "title": "Water Utility",
        "amount": "45.50",
        "currency": "USD",
        "cadence": "monthly",
        "due_day": 15,
        "due_time": "09:00:00",
        "timezone": "America/New_York",
        "channels": ["push", "sms"],
        "start_date": "2026-01-01",
    }

    r1 = await api_client.post(
        "/api/v1/reminders",
        json=payload,
        headers=_headers(sample_user.id, **{"Idempotency-Key": "idem-water-1"}),
    )
    assert r1.status_code == 201
    created_id = r1.json()["id"]

    # Replay with identical key and payload returns same ID and Replayed header
    r2 = await api_client.post(
        "/api/v1/reminders",
        json=payload,
        headers=_headers(sample_user.id, **{"Idempotency-Key": "idem-water-1"}),
    )
    assert r2.status_code == 201
    assert r2.headers.get("Idempotency-Replayed") == "true"
    assert r2.json()["id"] == created_id

    # Reusing key with different payload yields 409 RFC 7807 conflict
    mutated = {**payload, "amount": "99.00"}
    r3 = await api_client.post(
        "/api/v1/reminders",
        json=mutated,
        headers=_headers(sample_user.id, **{"Idempotency-Key": "idem-water-1"}),
    )
    assert r3.status_code == 409
    assert r3.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    assert r3.json()["code"] == "idempotency_conflict"


@pytest.mark.asyncio
async def test_optimistic_locking_and_soft_delete(
    api_client: AsyncClient,
    sample_user: User,
) -> None:
    create_resp = await api_client.post(
        "/api/v1/reminders",
        json={
            "title": "Internet",
            "amount": "60.00",
            "currency": "USD",
            "due_day": 10,
            "timezone": "UTC",
            "start_date": "2026-01-01",
        },
        headers=_headers(sample_user.id),
    )
    assert create_resp.status_code == 201
    rem = create_resp.json()
    rem_id = rem["id"]
    assert rem["version"] == 1

    # Missing version yields 400 RFC 7807
    missing_ver = await api_client.patch(
        f"/api/v1/reminders/{rem_id}",
        json={"amount": "65.00"},
        headers=_headers(sample_user.id),
    )
    assert missing_ver.status_code == 400
    assert missing_ver.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)

    # Valid update increments version to 2
    ok_patch = await api_client.patch(
        f"/api/v1/reminders/{rem_id}",
        json={"version": 1, "amount": "65.00"},
        headers=_headers(sample_user.id),
    )
    assert ok_patch.status_code == 200
    assert ok_patch.json()["version"] == 2
    assert ok_patch.headers["etag"] == '"2"'

    # Stale version 1 yields 409 optimistic_lock_conflict
    stale_patch = await api_client.patch(
        f"/api/v1/reminders/{rem_id}",
        json={"amount": "70.00"},
        headers=_headers(sample_user.id, **{"If-Match": '"1"'}),
    )
    assert stale_patch.status_code == 409
    assert stale_patch.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    assert stale_patch.json()["code"] == "optimistic_lock_conflict"

    # Soft delete with current version succeeds
    del_resp = await api_client.delete(
        f"/api/v1/reminders/{rem_id}",
        headers=_headers(sample_user.id, **{"If-Match": '"2"'}),
    )
    assert del_resp.status_code == 204

    # Subsequent GET returns 404 RFC 7807
    get_deleted = await api_client.get(
        f"/api/v1/reminders/{rem_id}",
        headers=_headers(sample_user.id),
    )
    assert get_deleted.status_code == 404
    assert get_deleted.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)


@pytest.mark.asyncio
async def test_cursor_pagination_on_reminders(
    api_client: AsyncClient,
    sample_user: User,
) -> None:
    created_ids: list[str] = []
    for idx in range(5):
        resp = await api_client.post(
            "/api/v1/reminders",
            json={
                "title": f"Subscription #{idx}",
                "amount": f"{10 + idx}.00",
                "currency": "USD",
                "due_day": 5,
                "timezone": "UTC",
                "start_date": "2026-01-01",
            },
            headers=_headers(sample_user.id),
        )
        assert resp.status_code == 201
        created_ids.append(resp.json()["id"])

    seen_ids: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page_resp = await api_client.get(
            "/api/v1/reminders",
            params=params,
            headers=_headers(sample_user.id),
        )
        assert page_resp.status_code == 200
        data = page_resp.json()
        pages += 1
        seen_ids.extend(item["id"] for item in data["items"])
        if not data["has_more"]:
            assert data["next_cursor"] is None
            break
        cursor = data["next_cursor"]
        assert cursor is not None

    assert pages == 3
    assert len(seen_ids) == 5
    assert set(seen_ids) == set(created_ids)


@pytest.mark.asyncio
async def test_occurrence_list_snooze_and_mark_paid(
    api_client: AsyncClient,
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    now = datetime.now(timezone.utc)
    reminder = Reminder(
        user_id=sample_user.id,
        title="Gym Membership",
        amount=Decimal("49.00"),
        currency="USD",
        cadence=ReminderCadence.MONTHLY.value,
        due_day=20,
        due_time=time(9, 0),
        timezone="UTC",
        channels=["push"],
        start_date=date(2026, 1, 1),
    )
    db_session.add(reminder)
    await db_session.flush()

    occ = ReminderOccurrence(
        reminder_id=reminder.id,
        user_id=sample_user.id,
        due_date=date(2026, 2, 20),
        due_at=now + timedelta(days=2),
        scheduled_at=now + timedelta(days=2),
        amount=Decimal("49.00"),
        currency="USD",
        status=OccurrenceStatus.PENDING.value,
    )
    db_session.add(occ)
    await db_session.commit()

    # List occurrences
    list_resp = await api_client.get(
        "/api/v1/occurrences",
        params={"status": "pending"},
        headers=_headers(sample_user.id),
    )
    assert list_resp.status_code == 200
    assert len(list_resp.json()["items"]) == 1

    # Invalid snooze (past timestamp) -> 422 RFC 7807
    bad_snooze = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/snooze",
        json={"snoozed_until": (now - timedelta(hours=1)).isoformat()},
        headers=_headers(sample_user.id),
    )
    assert bad_snooze.status_code == 422
    assert bad_snooze.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)

    # Valid snooze by 90 minutes
    snooze_resp = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/snooze",
        json={"snooze_minutes": 90},
        headers=_headers(sample_user.id),
    )
    assert snooze_resp.status_code == 200
    assert snooze_resp.json()["status"] == "snoozed"
    assert snooze_resp.json()["snoozed_until"] is not None

    # Mark paid
    paid_resp = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/mark-paid",
        json={},
        headers=_headers(sample_user.id),
    )
    assert paid_resp.status_code == 200
    assert paid_resp.json()["status"] == "paid"
    assert paid_resp.json()["paid_at"] is not None

    # Cannot snooze an already-paid occurrence -> 409 RFC 7807
    snooze_after_paid = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/snooze",
        json={"snooze_minutes": 30},
        headers=_headers(sample_user.id),
    )
    assert snooze_after_paid.status_code == 409
    assert snooze_after_paid.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
