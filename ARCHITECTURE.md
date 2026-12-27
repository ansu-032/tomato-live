# Tomato Live — System Architecture

This document explains the internal design of **Tomato Live** in simple, clear terms.

---

## 1. High-Level Architecture

```mermaid
flowchart LR
    C["Customer"] -->|"POST /api/orders (PLACED)"| API["FastAPI"]
    P["Payment Webhook"] -->|"POST /api/payments/webhook (ACCEPTED)"| API
    R["Restaurant"] -->|"POST /api/orders/:id/status (READY)"| API
    API -->|"LPUSH order_id"| Q["Redis Queue (dispatch:queue)"]
    Q -->|"BRPOP"| W["Async Dispatch Worker"]
    W -->|"GEOSEARCH + 60s TTL"| RD["Redis GEO (riders:geo)"]
    W -->|"Create 30s Offer"| DB["PostgreSQL"]
    D["Rider"] -->|"Accept Offer (Row Lock)"| DB
    D -->|"Ping GPS every 5s"| RD
    API -->|"SSE Stream + ETA"| C
```

---

## 2. Why PostgreSQL + Redis?

- **PostgreSQL (Source of Truth):** Stores durable data (`actors`, `orders`, `offers`, `payment_events`) and provides **row-level locking (`SELECT ... FOR UPDATE`)** so parallel dispatch never assigns one order to two riders or exceeds a rider's capacity.
- **Redis (Real-Time Layer):** Handles high-frequency operations that would overwhelm a SQL database:
  - `riders:geo`: Geospatial index (`GEOADD` / `GEOSEARCH`) for instant nearest-rider lookup.
  - `rider:alive:{id}`: 60-second TTL key refreshed on every GPS ping. If a rider is silent for 60s, the key expires and they are automatically offline.
  - `dispatch:queue`: Async list (`LPUSH` / `BRPOP`) decoupling HTTP requests from background dispatch.
  - `order:track:{id}`: Pub/Sub channel pushing live location, status, and ETA updates to SSE subscribers.
  - Rate-limiting keys in `src/middleware.py`.

---

## 3. PostgreSQL Schema (`src/models.py`)

All primary keys and foreign keys use native PostgreSQL `UUID`.

1. **`actors`**
   - `id` (UUID PK), `role` (`customer` | `restaurant` | `rider` | `admin`), `name`, `lat`, `lng`, `capacity` (int, nullable—set only for riders), `active_orders_count` (int, default `0`), `created_at`.
2. **`orders`**
   - `id` (UUID PK), `customer_id` (FK), `restaurant_id` (FK), `rider_id` (nullable FK), `status`, `total`, `idempotency_key` (UNIQUE), `pickup_lat`, `pickup_lng`, `dropoff_lat`, `dropoff_lng`, `created_at`, `updated_at`, `ready_at`, `picked_up_at`, `delivered_at`.
3. **`offers`**
   - `id` (UUID PK), `order_id` (FK), `rider_id` (FK), `status` (`PENDING` | `ACCEPTED` | `EXPIRED` | `REJECTED` | `CANCELLED`), `expires_at` (30s window), `created_at`.
   - Unique constraint `(order_id, rider_id)` prevents offering the same order to the same rider twice.
4. **`payment_events`**
   - `id` (UUID PK), `event_id` (UNIQUE), `order_id` (FK), `event_type`, `amount`, `created_at`.

---

## 4. Order State Machine & Idempotency

- **Idempotency (`POST /api/orders`):** Requires an `Idempotency-Key` header. If the key already exists in `orders`, the existing order is returned instead of creating a duplicate.
- **State Machine (`src/state_machine.py`):**
  - `PLACED` → `ACCEPTED` (via signed `payment.succeeded` webhook) or `CANCELLED`
  - `ACCEPTED` → `READY` or `CANCELLED`
  - `READY` → `PICKED_UP` or `CANCELLED`
  - `PICKED_UP` → `DELIVERED`
  - `DELIVERED` / `CANCELLED` → terminal states (no further transitions)

---

## 5. Async Dispatch, Batching & Race Safety

1. **Queueing:** When an order transitions to `READY`, `POST /api/orders/{id}/status` pushes `order_id` to `dispatch:queue` and returns immediately.
2. **Dispatch Worker (`src/dispatch.py`):**
   - Pops `order_id` from `dispatch:queue`.
   - Queries `riders:geo` within 10 km, filters out offline riders (`rider:alive:{id}` missing), riders at capacity (`active_orders_count >= capacity`), and riders already offered this order.
   - Supports **order batching** for riders carrying `< capacity` orders.
   - Inserts a `PENDING` offer with `expires_at = now + 30s`.
3. **30-Second Expiry Loop:** Every 2 seconds, marks expired `PENDING` offers as `EXPIRED` and re-queues their `order_id` to `dispatch:queue` so the next nearest rider gets the offer.
4. **Deadlock-Free Acceptance (`POST /api/riders/{id}/offers/{offerId}/accept`):**
   - Locks rows in a strict order: **`Order` → `Offer` → `Actor`** using `SELECT ... FOR UPDATE`.
   - Guarantees **never two riders for one order** and **never more than capacity for one rider** under parallel requests.

---

## 6. Payment Webhook Security (`src/routers/payments.py`)

- Verifies `X-Signature: t=<unix>,v1=<hex HMAC-SHA256(WEBHOOK_SECRET, "<t>.<raw_body>")>` using `hmac.compare_digest`.
- Checks `payment_events.event_id` for idempotency so duplicate webhooks are safely ignored.
- Transitions `PLACED → ACCEPTED` only on `payment.succeeded`.

---

## 7. Live Tracking (SSE) & AI Support

- **Live Tracking (`GET /api/orders/{id}/track`):** Sends an initial snapshot (current status, rider position from `riders:geo`, and Haversine ETA) and streams real-time updates from Redis Pub/Sub (`order:track:{id}`).
- **AI Support (`POST /api/support/ask`):** Calls `tool_get_order_snapshot` and `tool_classify_delay` against live PostgreSQL + Redis data—never inventing a status—and classifies delay reasons (`WAITING_FOR_PAYMENT_OR_ACCEPTANCE`, `PREPARATION_DELAY`, `NO_ONLINE_RIDERS`, `DISPATCH_DELAY`, `IN_TRANSIT`, `ON_TIME`).
