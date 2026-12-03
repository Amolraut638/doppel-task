# PayReminder

Production-grade payment reminder scheduling, occurrence generation, and multi-channel notification backend built as a **modular monolith** with **FastAPI**, **SQLAlchemy 2 (async)**, **PostgreSQL**, **Redis**, **Celery**, **Alembic**, and **Docker Compose**.

---

## Architecture

```mermaid
flowchart LR
    Client["Client / Mobile / Web"] -->|HTTPS + X-User-Id + Idempotency-Key| API["FastAPI API (Async)"]
    API -->|Async SQLAlchemy 2| PG[("PostgreSQL 16")]
    API -->|Idempotency Cache & Locks| Redis[("Redis 7")]

    Beat["Celery Beat"] -->|Daily 00:05 UTC| GenTask["Generator Task\n(35-Day Horizon + 0-30m Jitter)"]
    Beat -->|Every 60s| DispTask["Dispatcher Task\n(SKIP LOCKED + Stale Rescue)"]

    GenTask -->|INSERT ON CONFLICT DO NOTHING| PG
    DispTask -->|Rescue stale queued >5m\nSELECT FOR UPDATE SKIP LOCKED| PG
    DispTask -->|Enqueue after commit| NotifQ["Celery Queue:\nnotifications"]

    NotifQ --> Worker["Celery Notification Worker\n(Escalation + Circuit Breaker)"]
    Worker -->|Idempotent Stage Log & Next Stage| PG
    Worker -->|Circuit State| Redis
    Worker -->|Fallback Chain| Providers["Mock Provider Interface\n(Push -> WhatsApp -> SMS)"]

    Worker -->|Transient Failure\nExp Backoff + Jitter| NotifQ
    Worker -->|All Channels Exhausted| DLQ["Dead Letter Queue\n(Redis List + Celery dlq + DB dlq)"]
```

### Core Capabilities

1. **Scheduling as Data (`app/models/`)**
   - `users`: contact channels (`push_token`, `whatsapp_number`, `phone_e164`), timezone, channel preferences.
   - `reminders`: recurring/one-time rules, `category` (`SALARY`, `BILL`, `OTHER`), `due_day` (1–31), `due_time`, `remind_days_before` (0–15), `escalate`, IANA `timezone`, `version` (optimistic locking), `deleted_at` (soft delete), active unique `(user_id, title, category)` index.
   - `reminder_occurrences`: materialized payment cycles with `period` (`YYYY-MM`), `UNIQUE (reminder_id, due_date)`, `scheduled_at` (UTC), `due_at` (UTC), `escalation_stage` (`lead`, `due_day`, `overdue`), `overdue_nudges_sent`, `snooze_count`, and lifecycle status (`pending`, `queued`, `sent`, `paid`, `snoozed`, `skipped`, `failed`).
   - `notification_log`: append-style delivery audit trail protected by `UNIQUE (idempotency_key)` (`occ:{id}:st:{stage}:n:{nudge}:ch:{channel}:att:{attempt}`).
2. **Reminders CRUD (`/api/v1/reminders`)**
   - Strict Pydantic v2 validation: `amount > 0` up to `10,000,000.00`, ISO-4217 currency, `due_day` 1–31, `remind_days_before` 0–15, valid IANA timezones, max **50 active reminders/user**, and duplicate `(title, category)` rejection.
   - Editing (`PATCH`) enforces optimistic locking (`version` / `If-Match`) and **regenerates future `pending` occurrences** immediately.
   - Soft delete (`DELETE`) sets `deleted_at` and skips open `pending`/`snoozed` occurrences.
   - Keyset cursor pagination (`(created_at, id)` / `(scheduled_at, id)`) + category filtering.
   - Redis-backed `Idempotency-Key` support across all write endpoints (`POST`, `PATCH`, `DELETE`).
3. **Occurrences Workflow (`/api/v1/occurrences`)**
   - Filterable cursor-paginated listing (`?month=YYYY-MM`, `status`, `reminder_id`, `due_from`, `due_to`).
   - `POST /mark-paid` (idempotent; stops escalation chain).
   - `POST /snooze` (`snooze_minutes` or timezone-aware future `snoozed_until`, **capped at 3 snoozes**).
4. **Daily Generator (`app/services/generator_service.py`)**
   - Pre-materializes the next **35 days** in each reminder's local IANA timezone.
   - Clamps `due_day=31` to month end (Feb 28/29, Apr 30).
   - Resolves DST transitions deterministically (`fold=0` on fall-back, post-transition shift on spring-forward gaps).
   - Smooths 1st–5th of month bursts with deterministic **0–30 minute hash jitter** per `(reminder_id, due_date)`.
   - Idempotent via `INSERT ... ON CONFLICT (reminder_id, due_date) DO NOTHING`.
5. **Per-Minute Dispatcher (`app/services/dispatcher_service.py`)**
   - Rescues stale `queued` rows (`queued_at` older than 5 minutes) to recover from worker crashes.
   - Executes `SELECT ... FROM reminder_occurrences ... FOR UPDATE OF reminder_occurrences SKIP LOCKED LIMIT :batch_size` and enqueues Celery tasks **only after transaction commit**.
6. **Notification Worker (`app/services/notification_service.py`, `app/workers/`)**
   - Pluggable `NotificationProvider` interface (`MockPushProvider`, `MockWhatsAppProvider`, `MockSMSProvider`).
   - Redis-backed per-channel **Circuit Breaker** that bypasses unhealthy channels immediately.
   - Exponential backoff retries with jitter + ordered channel fallback (`push -> whatsapp -> sms`).
   - Multi-stage **escalation chain**: T-`lead_days` → `due_day` → daily `overdue` nudges (up to 7) until marked paid.
   - Dead-Letter Queue (Redis list + Celery `dlq` queue + `notification_log` `dlq` record).
7. **RFC 7807 Problem Details (`app/core/errors.py`)**
   - Every error returns `application/problem+json` (`type`, `title`, `status`, `detail`, `instance`, `code`, `errors`).

---

## Scale Math (Back-of-the-Envelope Capacity Estimation)

Assume **1,000,000 active users**, averaging **6 active reminders/user** = **6,000,000 active reminders**.

| Metric | Calculation | Estimate |
|---|---|---|
| **Occurrences generated / month** | ~6M reminders × ~1.05 cycles/mo | **~6.3M rows/month** (~210K rows/day steady state) |
| **Storage (1 year retention)** | `reminder_occurrences`: ~75M rows × ~260 B ≈ 19.5 GB + indexes ~12 GB<br>`notification_log`: ~110M rows × ~350 B ≈ 38.5 GB | ~70–80 GB/year (partition `reminder_occurrences` monthly by `period`/`due_date`; archive >12 months) |
| **1st–5th of month burst peak** | Suppose 1M reminders fire on the 1st morning hour; 0–30 min burst jitter spreads load across a 30-min window | **~1,000,000 ÷ 1,800s ≈ 555 sends/sec** peak |
| **Dispatcher claiming capacity** | Batch size `500`, 4 concurrent `SKIP LOCKED` dispatchers | >2,000 rows/sec claimed (>3.5× peak headroom) |
| **Notification worker concurrency** | At 150 ms avg provider latency, 1 async/prefork slot ≈ 6.6 sends/sec | **~85 worker slots** (or 15–20 async workers) handle 555 sends/sec |
| **Redis memory** | 300K daily idempotency keys × ~1 KB × 24h TTL + Celery queues + circuit keys | **< 512 MB RAM** |

---

## Architectural Trade-Offs & Next Steps

| Decision | Chosen Approach | Trade-Off / Next Step |
|---|---|---|
| **Modular Monolith vs. Microservices** | API, generator, dispatcher, and workers share models/services in one repo, deployed as separate containers | Faster iteration & single Alembic schema for a small team; worker/API services still scale independently. |
| **Scheduling as Data vs. Per-User Timers** | 35-day pre-materialized `reminder_occurrences` + `SKIP LOCKED` | Simple `O(log N)` indexed dispatch queries and per-occurrence paid/snooze/escalation state. Beyond ~10M users, shard by `user_id` or offload hot-window timers to a Redis Sorted Set. |
| **Enqueue after Commit vs. Transactional Outbox** | Claim `queued`, commit, then `apply_async` | Simpler than Debezium; rare post-commit crash window is closed by the dispatcher's **stale-`queued` rescue**. |
| **Stub Auth (`X-User-Id`) vs. Phone OTP + JWT** | Validated `X-User-Id` header enforces tenant isolation on every query | Replace `get_current_user_id` in `app/api/deps.py` with JWT verification + rate-limited `/v1/auth/otp` & `/v1/auth/verify`. |
| **Mock Providers vs. Live Integrations** | `NotificationProvider` ABC with mock FCM / WhatsApp / SMS | Swap in FCM, WhatsApp Cloud / MSG91, and Twilio adapters plus UPI one-tap payment deep links. |

---

## Quickstart

### 1. Run End-to-End Local Demo (No Docker Required)

```bash
pip install -e ".[dev]"
make demo
make test
```

### 2. Run Full Stack with Docker Compose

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

To run `pytest` against a live PostgreSQL database (including real multi-connection `FOR UPDATE SKIP LOCKED`):

```bash
TEST_DATABASE_URL=postgresql+asyncpg://payreminder:payreminder@localhost:5432/payreminder pytest -v
```
