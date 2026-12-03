# PayReminder

Production-grade payment reminder scheduling, occurrence generation, and multi-channel notification backend built with **FastAPI**, **SQLAlchemy 2 (async)**, **PostgreSQL**, **Redis**, **Celery**, **Alembic**, and **Docker Compose**.

---

## Architecture

```mermaid
flowchart LR
    Client["Client / Mobile / Web"] -->|HTTPS + Idempotency-Key| API["FastAPI API (Async)"]
    API -->|Async SQLAlchemy 2| PG[("PostgreSQL 16")]
    API -->|Idempotency Cache & Locks| Redis[("Redis 7")]

    Beat["Celery Beat"] -->|Daily 00:05 UTC| GenTask["Generator Task\n(35-Day Horizon)"]
    Beat -->|Every 60s| DispTask["Dispatcher Task\n(SKIP LOCKED)"]

    GenTask -->|INSERT ON CONFLICT DO NOTHING| PG
    DispTask -->|SELECT FOR UPDATE SKIP LOCKED\nstatus: pending/snoozed -> queued| PG
    DispTask -->|Enqueue after commit| NotifQ["Celery Queue:\nnotifications"]

    NotifQ --> Worker["Celery Notification Worker"]
    Worker -->|Idempotent Log & State| PG
    Worker -->|Try Ordered Channels| Providers["Mock Provider Interface\n(Push -> WhatsApp -> SMS)"]

    Worker -->|Transient Failure\nExp Backoff + Jitter| NotifQ
    Worker -->|All Channels Exhausted| DLQ["Dead Letter Queue\n(Redis List + Celery dlq + DB dlq)"]
```

### Core Capabilities

1. **Data Model (`app/models/`)**
   - `users`: contact channels (`push_token`, `whatsapp_number`, `phone_e164`), timezone, channel preferences.
   - `reminders`: recurring/one-time rules, `due_day` (1–31), `due_time`, `remind_days_before`, IANA `timezone`, `version` (optimistic locking), `deleted_at` (soft delete).
   - `reminder_occurrences`: materialized payment cycles with `UNIQUE (reminder_id, due_date)` (`uq_occurrence_reminder_due_date`), `scheduled_at` (UTC), `due_at` (UTC), lifecycle status (`pending`, `queued`, `sent`, `paid`, `snoozed`, `skipped`, `failed`).
   - `notification_log`: append-style delivery audit trail protected by `UNIQUE (idempotency_key)` (`uq_notification_log_idempotency_key`).
2. **Reminders CRUD (`/api/v1/reminders`)**
   - Strict Pydantic v2 validation (positive decimal amounts, ISO-4217 currency, valid IANA timezones, date range checks).
   - Soft delete (`deleted_at` + auto-skipping open `pending`/`snoozed` occurrences).
   - Optimistic locking via `version` field or `If-Match` ETag header (atomic `WHERE version = :expected` update, returning HTTP `409 Conflict` on mismatch).
   - Keyset cursor pagination (`(created_at, id)` / `(scheduled_at, id)`).
   - Redis-backed `Idempotency-Key` middleware/service with canonical request payload hashing and concurrent in-flight lock protection.
3. **Occurrences Workflow (`/api/v1/occurrences`)**
   - Filterable cursor-paginated listing (`status`, `reminder_id`, `due_from`, `due_to`).
   - `POST /mark-paid` (idempotent state transition to `paid`).
   - `POST /snooze` (`snooze_minutes` or timezone-aware future `snoozed_until`, rescheduling `scheduled_at` for future dispatcher pickup).
4. **Daily Generator (`app/services/generator_service.py`)**
   - Pre-materializes the next **35 days** of occurrences in each reminder's local IANA timezone.
   - Clamps `due_day=31` to month end (e.g., Feb 28/29, Apr 30).
   - Resolves DST transitions deterministically (`fold=0` on fall-back, post-transition shift on spring-forward gaps).
   - Idempotent via `INSERT ... ON CONFLICT (reminder_id, due_date) DO NOTHING`.
5. **Per-Minute Dispatcher (`app/services/dispatcher_service.py`)**
   - Executes `SELECT ... FROM reminder_occurrences ... FOR UPDATE OF reminder_occurrences SKIP LOCKED LIMIT :batch_size` inside a transaction.
   - Atomically transitions claimed rows to `queued` and enqueues Celery tasks **only after transaction commit** to eliminate stale reads and double sends across concurrent dispatcher instances.
6. **Notification Worker (`app/services/notification_service.py`, `app/workers/tasks.py`)**
   - Pluggable `NotificationProvider` interface (`MockPushProvider`, `MockWhatsAppProvider`, `MockSMSProvider`).
   - Per-channel exponential backoff retries with jitter (`min(max_delay, base * 2^(attempt-1)) * jitter`).
   - Ordered channel fallback (`push -> whatsapp -> sms`), skipping channels with missing user contact info.
   - Dead-Letter Queue (Redis list + Celery `dlq` queue + `notification_log` `dlq` record) when all channels exhaust retries.
   - Idempotent logging via `idempotency_key` so Celery task redelivery never triggers duplicate provider sends.
7. **RFC 7807 Problem Details (`app/core/errors.py`)**
   - All `4xx`/`5xx` and validation errors serialize as `application/problem+json` (`type`, `title`, `status`, `detail`, `instance`, `code`, `errors`).

---

## Scale Math (Back-of-the-Envelope Capacity Estimation)

Assume **1,000,000 active users**, averaging **4 active reminders/user** = **4,000,000 active reminders**.

| Metric | Calculation | Estimate |
|---|---|---|
| **Occurrences generated / month** | ~4M reminders × ~1.05 cycles/mo | ~4.2M rows/month (~140K rows/day) |
| **Daily generator write load** | 140K new rows/day (steady-state); initial backfill 35-day window ≈ 4.6M rows | ~500-row batch `INSERT ON CONFLICT` finishes in < 30s/day |
| **Storage (1 year retention)** | `reminder_occurrences`: 50M rows × ~250 B ≈ 12.5 GB (+ indexes ~8 GB)<br>`notification_log`: ~65M rows × ~350 B ≈ 22.8 GB | ~45–55 GB/year (easily fits single primary + read replica, partitionable by `due_date` / `created_at` month) |
| **Dispatcher average throughput** | 4.2M notifications/month ÷ (30 × 1,440 min) | **~97 sends/min** average |
| **Top-of-hour burst (09:00 local)** | Assume 35% of daily volume lands in peak timezone 09:00–09:05 window: ~50K sends in 5 min | **~10,000 sends/min (~167 sends/sec)** |
| **Dispatcher batching** | With `batch_size = 500` and 4 concurrent dispatcher workers using `SKIP LOCKED` | 2,000 rows claimed/sec (~120K/min capacity, >10× headroom) |
| **Notification worker concurrency** | At 150 ms avg provider HTTP latency, 1 async/prefork worker slot ≈ 6.6 msg/s | **30–50 worker concurrency** handles peak 167 msg/s comfortably |
| **Redis memory (Idempotency + Celery)** | 200K API writes/day × ~1 KB × 24h TTL ≈ 200 MB + broker queues < 50 MB | **< 512 MB RAM** |

---

## Architectural Trade-Offs

| Decision | Chosen Approach | Trade-Off / Alternative |
|---|---|---|
| **Pre-materialized occurrences vs. dynamic recurrence evaluation** | Daily generator materializes 35 days into `reminder_occurrences` | Slightly higher DB storage, but enables simple `O(log N)` indexed dispatch queries (`(status, scheduled_at)`), per-occurrence snooze/paid state, and safe `SKIP LOCKED` concurrency. |
| **`SELECT FOR UPDATE SKIP LOCKED` vs. distributed Redis locks** | PostgreSQL row-level `SKIP LOCKED` + post-commit Celery enqueue | Avoids dual-system lock drift (Redis lock expiring while DB write stalls); keeps transactional state and queue ownership atomic inside PostgreSQL. Requires PostgreSQL (single cluster bottleneck past ~10K writes/s, solvable by sharding by `user_id`). |
| **Enqueue after DB commit vs. Transactional Outbox** | Claim & commit `status='queued'`, then call `apply_async` | Simpler than a separate Debezium/outbox poller. Tiny crash window between DB commit and broker publish is mitigated by a periodic stale-`queued` reaper (>5 min old `queued_at` without `sent_at`) in production. |
| **Keyset cursor pagination vs. `OFFSET/LIMIT`** | Keyset pagination on `(created_at, id)` / `(scheduled_at, id)` | Cannot jump to arbitrary page N, but guarantees `O(1)` index seeks and zero skipped/duplicated rows when items are inserted concurrently. |
| **Optimistic locking vs. pessimistic row locks in API** | `version` integer column + `If-Match` ETag (`409 Conflict` on mismatch) | Avoids holding DB locks across client think-time; clients must handle 409 retries cleanly. |
| **Soft delete (`deleted_at`) vs. hard delete** | Nullable `deleted_at` + auto-skip open occurrences | Preserves audit history and foreign keys to `notification_log`; requires `deleted_at IS NULL` predicates (enforced via `ReminderService` + partial/composite index). |

---

## Quickstart

### 1. Run with Docker Compose

```bash
cp .env.example .env
make up
make seed
```

Services started:
- **FastAPI**: `http://localhost:8000` (Swagger UI at `/docs`)
- **PostgreSQL 16**: `localhost:5432`
- **Redis 7**: `localhost:6379`
- **Celery Worker** (`default`, `notifications`, `dlq` queues)
- **Celery Beat** (daily generator + per-minute dispatcher)

### 2. Local Development & Tests

```bash
pip install -e ".[dev]"
pytest -v
```

By default, `pytest` runs cleanly against an isolated async SQLite + `fakeredis` harness. To run tests against a live PostgreSQL instance (including real multi-connection `SELECT FOR UPDATE SKIP LOCKED` testing):

```bash
TEST_DATABASE_URL=postgresql+asyncpg://payreminder:payreminder@localhost:5432/payreminder pytest -v
```

### 3. Example API Requests

Create a reminder with an `Idempotency-Key`:

```bash
curl -X POST http://localhost:8000/api/v1/reminders \
  -H "Content-Type: application/json" \
  -H "X-User-Id: 11111111-1111-1111-1111-111111111111" \
  -H "Idempotency-Key: rent-2026-01" \
  -d '{
    "title": "Rent",
    "amount": "2400.00",
    "currency": "USD",
    "cadence": "monthly",
    "due_day": 31,
    "due_time": "09:00:00",
    "timezone": "America/New_York",
    "channels": ["push", "whatsapp", "sms"],
    "start_date": "2026-01-01"
  }'
```

Update with optimistic locking (`version` or `If-Match`):

```bash
curl -X PATCH http://localhost:8000/api/v1/reminders/<id> \
  -H "Content-Type: application/json" \
  -H "X-User-Id: 11111111-1111-1111-1111-111111111111" \
  -H "If-Match: \"1\"" \
  -d '{"amount": "2500.00"}'
```

Snooze or mark an occurrence paid:

```bash
curl -X POST http://localhost:8000/api/v1/occurrences/<occ_id>/snooze \
  -H "Content-Type: application/json" \
  -H "X-User-Id: 11111111-1111-1111-1111-111111111111" \
  -d '{"snooze_minutes": 60}'

curl -X POST http://localhost:8000/api/v1/occurrences/<occ_id>/mark-paid \
  -H "Content-Type: application/json" \
  -H "X-User-Id: 11111111-1111-1111-1111-111111111111" \
  -d '{}'
```
