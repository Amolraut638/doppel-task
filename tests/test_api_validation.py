"""Tests for API CRUD, Pydantic validation, RFC 7807 errors, optimistic locking, soft delete, cursor pagination, caps, regeneration, tenant isolation, and idempotency."""

import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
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
        "title": "   ",
        "amount": "-10.00",
        "currency": "usd",
        "due_day": 35,
        "remind_days_before": 20,  # max 15
        "timezone": "Mars/Olympus",
        "channels": [],
        "start_date": "2026-05-10",
        "end_date": "2026-05-01",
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
    assert isinstance(body["errors"], list) and len(body["errors"]) >= 6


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
        "category": "BILL",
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

    r2 = await api_client.post(
        "/api/v1/reminders",
        json=payload,
        headers=_headers(sample_user.id, **{"Idempotency-Key": "idem-water-1"}),
    )
    assert r2.status_code == 201
    assert r2.headers.get("Idempotency-Replayed") == "true"
    assert r2.json()["id"] == created_id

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
async def test_duplicate_title_category_and_50_reminder_cap(
    api_client: AsyncClient,
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    base = {
        "title": "Cook Salary",
        "category": "SALARY",
        "amount": "8000.00",
        "currency": "INR",
        "due_day": 1,
        "timezone": "Asia/Kolkata",
        "start_date": "2026-01-01",
    }
    r1 = await api_client.post("/api/v1/reminders", json=base, headers=_headers(sample_user.id))
    assert r1.status_code == 201

    # Same title + same category -> 409 duplicate_reminder
    dup = await api_client.post("/api/v1/reminders", json=base, headers=_headers(sample_user.id))
    assert dup.status_code == 409
    assert dup.json()["code"] == "duplicate_reminder"

    # Same title + different category is allowed
    diff_cat = await api_client.post(
        "/api/v1/reminders",
        json={**base, "category": "BILL"},
        headers=_headers(sample_user.id),
    )
    assert diff_cat.status_code == 201

    # Seed 48 more reminders to hit max_reminders_per_user=50
    limit = get_settings().max_reminders_per_user
    for idx in range(limit - 2):
        db_session.add(
            Reminder(
                user_id=sample_user.id,
                title=f"Bulk Bill {idx}",
                category="BILL",
                amount=Decimal("10.00"),
                currency="USD",
                due_day=10,
                due_time=time(9, 0),
                timezone="UTC",
                channels=["push"],
                start_date=date(2026, 1, 1),
            )
        )
    await db_session.commit()

    over_cap = await api_client.post(
        "/api/v1/reminders",
        json={**base, "title": "51st Reminder", "category": "OTHER"},
        headers=_headers(sample_user.id),
    )
    assert over_cap.status_code == 422
    assert over_cap.json()["code"] == "reminder_limit_exceeded"


@pytest.mark.asyncio
async def test_optimistic_locking_regeneration_and_soft_delete(
    api_client: AsyncClient,
    sample_user: User,
) -> None:
    today = date.today()
    create_resp = await api_client.post(
        "/api/v1/reminders",
        json={
            "title": "Internet",
            "category": "BILL",
            "amount": "60.00",
            "currency": "USD",
            "due_day": today.day,
            "timezone": "UTC",
            "start_date": today.isoformat(),
        },
        headers=_headers(sample_user.id),
    )
    assert create_resp.status_code == 201
    rem = create_resp.json()
    rem_id = rem["id"]
    assert rem["version"] == 1

    # Verify initial occurrence was generated with amount 60.00
    occ_list_1 = await api_client.get(
        "/api/v1/occurrences",
        params={"reminder_id": rem_id},
        headers=_headers(sample_user.id),
    )
    assert occ_list_1.status_code == 200
    assert len(occ_list_1.json()["items"]) >= 1
    assert Decimal(occ_list_1.json()["items"][0]["amount"]) == Decimal("60.00")

    missing_ver = await api_client.patch(
        f"/api/v1/reminders/{rem_id}",
        json={"amount": "65.00"},
        headers=_headers(sample_user.id),
    )
    assert missing_ver.status_code == 400
    assert missing_ver.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)

    # Update with Idempotency-Key regenerates pending occurrences with amount 65.00
    ok_patch = await api_client.patch(
        f"/api/v1/reminders/{rem_id}",
        json={"version": 1, "amount": "65.00"},
        headers=_headers(sample_user.id, **{"Idempotency-Key": "patch-internet-1"}),
    )
    assert ok_patch.status_code == 200
    assert ok_patch.json()["version"] == 2
    assert ok_patch.headers["etag"] == '"2"'

    occ_list_2 = await api_client.get(
        "/api/v1/occurrences",
        params={"reminder_id": rem_id},
        headers=_headers(sample_user.id),
    )
    assert Decimal(occ_list_2.json()["items"][0]["amount"]) == Decimal("65.00")

    stale_patch = await api_client.patch(
        f"/api/v1/reminders/{rem_id}",
        json={"amount": "70.00"},
        headers=_headers(sample_user.id, **{"If-Match": '"1"'}),
    )
    assert stale_patch.status_code == 409
    assert stale_patch.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    assert stale_patch.json()["code"] == "optimistic_lock_conflict"

    del_resp = await api_client.delete(
        f"/api/v1/reminders/{rem_id}",
        headers=_headers(
            sample_user.id,
            **{"If-Match": '"2"', "Idempotency-Key": "del-internet-1"},
        ),
    )
    assert del_resp.status_code == 204

    # Replaying soft delete with same Idempotency-Key returns 204 idempotently
    del_replay = await api_client.delete(
        f"/api/v1/reminders/{rem_id}",
        headers=_headers(
            sample_user.id,
            **{"If-Match": '"2"', "Idempotency-Key": "del-internet-1"},
        ),
    )
    assert del_replay.status_code == 204
    assert del_replay.headers.get("Idempotency-Replayed") == "true"

    get_deleted = await api_client.get(
        f"/api/v1/reminders/{rem_id}",
        headers=_headers(sample_user.id),
    )
    assert get_deleted.status_code == 404
    assert get_deleted.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)


@pytest.mark.asyncio
async def test_cursor_pagination_and_tenant_isolation(
    api_client: AsyncClient,
    db_session: AsyncSession,
    sample_user: User,
) -> None:
    other_user = User(
        id=uuid.uuid4(),
        email="other@example.com",
        full_name="Other User",
        timezone="UTC",
    )
    db_session.add(other_user)
    await db_session.commit()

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

    # Tenant isolation: other_user cannot see or fetch sample_user's reminders
    other_list = await api_client.get("/api/v1/reminders", headers=_headers(other_user.id))
    assert other_list.status_code == 200
    assert other_list.json()["items"] == []

    other_get = await api_client.get(
        f"/api/v1/reminders/{created_ids[0]}",
        headers=_headers(other_user.id),
    )
    assert other_get.status_code == 404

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
async def test_occurrence_month_filter_snooze_cap_and_mark_paid(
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
        period="2026-02",
        due_date=date(2026, 2, 20),
        due_at=now + timedelta(days=2),
        scheduled_at=now + timedelta(days=2),
        amount=Decimal("49.00"),
        currency="USD",
        status=OccurrenceStatus.PENDING.value,
    )
    db_session.add(occ)
    await db_session.commit()

    # Month filter works
    month_hit = await api_client.get(
        "/api/v1/occurrences",
        params={"month": "2026-02"},
        headers=_headers(sample_user.id),
    )
    assert month_hit.status_code == 200
    assert len(month_hit.json()["items"]) == 1

    month_miss = await api_client.get(
        "/api/v1/occurrences",
        params={"month": "2026-03"},
        headers=_headers(sample_user.id),
    )
    assert month_miss.status_code == 200
    assert month_miss.json()["items"] == []

    # Invalid snooze (past timestamp) -> 422 RFC 7807
    bad_snooze = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/snooze",
        json={"snoozed_until": (now - timedelta(hours=1)).isoformat()},
        headers=_headers(sample_user.id),
    )
    assert bad_snooze.status_code == 422
    assert bad_snooze.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)

    # Snooze up to 3 times succeeds, 4th fails with snooze_limit_exceeded
    for i in range(1, 4):
        s_resp = await api_client.post(
            f"/api/v1/occurrences/{occ.id}/snooze",
            json={"snooze_minutes": 30 * i},
            headers=_headers(sample_user.id),
        )
        assert s_resp.status_code == 200
        assert s_resp.json()["status"] == "snoozed"
        assert s_resp.json()["snooze_count"] == i

    s4_resp = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/snooze",
        json={"snooze_minutes": 30},
        headers=_headers(sample_user.id),
    )
    assert s4_resp.status_code == 409
    assert s4_resp.json()["code"] == "snooze_limit_exceeded"

    # Mark paid stops the chain
    paid_resp = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/mark-paid",
        json={},
        headers=_headers(sample_user.id),
    )
    assert paid_resp.status_code == 200
    assert paid_resp.json()["status"] == "paid"
    assert paid_resp.json()["paid_at"] is not None

    snooze_after_paid = await api_client.post(
        f"/api/v1/occurrences/{occ.id}/snooze",
        json={"snooze_minutes": 30},
        headers=_headers(sample_user.id),
    )
    assert snooze_after_paid.status_code == 409
    assert snooze_after_paid.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
