# Tomato Live — Order Dispatch & Live Tracking Backend

**Tomato Live** is a real-time food-delivery order dispatch and live-tracking backend built with **FastAPI**, **PostgreSQL**, and **Redis**.

It is designed to handle high-frequency rider GPS pings, asynchronous background dispatch without blocking HTTP requests, race-safe rider assignment, signed payment webhooks, live Server-Sent Events (SSE) tracking with ETA updates, and tool-backed AI support.

---

## Project Structure

```text
tomato-live/
├── alembic/                  # Database migrations (Alembic)
│   └── versions/
│       └── 0001_initial_schema.py
├── frontend/                 # Optional live test dashboard (HTML/CSS/JS)
├── scripts/
│   └── simulator.py          # 200-order / 100-rider load simulator
├── src/
│   ├── main.py               # FastAPI app, lifespan (worker), /docs, /health, /
│   ├── config.py             # Environment settings (.env)
│   ├── db.py                 # Async SQLAlchemy engine & session maker
│   ├── models.py             # PostgreSQL tables (Actor, Order, Offer, PaymentEvent)
│   ├── auth.py               # JWT creation, verification, role checks
│   ├── errors.py             # Consistent JSON error format
│   ├── middleware.py         # Request ID, latency logging, CORS, rate limiting
│   ├── state_machine.py      # Legal order status transitions
│   ├── redis_client.py       # Redis GEO, 60s heartbeat, queue, pub/sub, ETA math
│   ├── dispatch.py           # Background dispatch worker + 30s offer expiry
│   └── routers/
│       ├── eval.py           # POST /api/eval/actors
│       ├── orders.py         # Order CRUD, status transitions, SSE /track
│       ├── payments.py       # Signed payment webhook
│       ├── riders.py         # Rider location pings, offers, race-safe accept
│       └── support.py        # AI support (POST /api/support/ask)
├── tests/
│   ├── test_api_e2e.py       # End-to-end API tests
│   └── test_dispatch_races.py# Parallel dispatch race tests
├── .env.example              # Environment variable template
├── pyproject.toml            # Project & pytest configuration
└── requirements.txt          # Python dependencies
```

---

## Environment Variables

| Variable | Description | Example |
| :--- | :--- | :--- |
| `DATABASE_URL` | Async PostgreSQL connection string | `postgresql+asyncpg://user:pass@host:5432/db?ssl=require` |
| `REDIS_URL` | Redis connection string (`rediss://` for TLS) | `rediss://default:pass@host:6379` |
| `JWT_SECRET` | Secret key for signing/verifying JWT tokens | `change_me` |
| `JWT_ALGORITHM` | JWT signing algorithm | `HS256` |
| `WEBHOOK_SECRET` | Secret for HMAC-SHA256 payment webhook | `whsec_aiopen_r2_test` |
| `ENABLE_EVAL_HOOKS` | Enable `POST /api/eval/actors` test hook | `true` |

---

## Local Setup

```bash
# 1. Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure .env
cp .env.example .env
# Edit .env with your PostgreSQL and Redis URLs

# 4. Run database migrations
alembic upgrade head

# 5. Start the server
uvicorn src.main:app --reload
```

- **OpenAPI Docs:** `http://127.0.0.1:8000/docs`
- **Dashboard UI:** `http://127.0.0.1:8000/`
- **Health Check:** `http://127.0.0.1:8000/health`

---

## Deployment (Render + Neon + Upstash)

- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `alembic upgrade head && uvicorn src.main:app --host 0.0.0.0 --port $PORT --workers 1`
- **Environment Variables:** Add all 6 keys from `.env` in Render's Environment tab.

---

## Consistent Error Format

Every error (validation, auth, domain, HTTP) returns:
```json
{
  "error": {
    "code": "INVALID_TRANSITION",
    "message": "Cannot transition order from PLACED to READY",
    "details": null
  }
}
```

---

## API Reference

| Method & Path | Role | Description |
| :--- | :--- | :--- |
| `GET /health` | Public | Health check (`{"status": "ok"}`) |
| `POST /api/eval/actors` | Public (if enabled) | Spawns test `riders`, `restaurants`, `customers` with JWTs |
| `POST /api/orders` | `customer`, `admin` | Idempotent order creation (`Idempotency-Key` header required) |
| `GET /api/orders/{id}` | Authenticated | Returns order JSON (`id`, `status`, `total`, etc.) |
| `POST /api/orders/{id}/status` | Authenticated | Transitions order status (`READY`, `PICKED_UP`, `DELIVERED`, `CANCELLED`) |
| `GET /api/orders/{id}/track` | Authenticated | SSE stream of live rider location, status, and ETA |
| `POST /api/payments/webhook` | Payment Provider | Verifies `X-Signature`, processes idempotently, marks `PLACED → ACCEPTED` |
| `POST /api/riders/{id}/location` | `rider`, `admin` | Updates Redis GEO + refreshes 60s online TTL + publishes ETA |
| `GET /api/riders/{id}/offers` | `rider`, `admin` | Lists active `PENDING` offers for the rider |
| `POST /api/riders/{id}/offers/{offerId}/accept` | `rider`, `admin` | Race-safe offer acceptance |
| `POST /api/support/ask` | Authenticated | Answers `"where is my order?"` / `"why is it late?"` from real data |

---

## Running Tests & Simulator

```bash
# End-to-end API tests
pytest -v tests/test_api_e2e.py

# Parallel dispatch race tests
pytest -v tests/test_dispatch_races.py

# 200-order / 100-rider load simulator
python scripts/simulator.py
```
