import hashlib
import hmac
import json
import time
import uuid

import httpx
import pytest

from src.auth import create_access_token
from src.config import settings
from src.db import async_session_maker
from src.main import app
from src.models import Actor, OrderStatus, Role


def sign_webhook(body_bytes: bytes, ts: int | None = None) -> str:
    t = str(ts if ts is not None else int(time.time()))
    sig = hmac.new(
        settings.webhook_secret.encode("utf-8"),
        f"{t}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"t={t},v1={sig}"


@pytest.mark.asyncio
async def test_auth_and_error_format():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(f"/api/orders/{uuid.uuid4()}")
        assert resp.status_code == 401
        body = resp.json()
        assert "error" in body
        assert body["error"]["code"] == "UNAUTHORIZED"


@pytest.mark.asyncio
async def test_order_idempotency_payment_webhook_and_support():
    async with async_session_maker() as db:
        customer = Actor(role=Role.CUSTOMER, name="test-cust")
        restaurant = Actor(role=Role.RESTAURANT, name="test-rest", lat=12.97, lng=77.59)
        db.add_all([customer, restaurant])
        await db.commit()
        cust_id, rest_id = customer.id, restaurant.id

    cust_token = create_access_token(cust_id, Role.CUSTOMER)
    rest_token = create_access_token(rest_id, Role.RESTAURANT)
    idem_key = f"idem-{uuid.uuid4()}"

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Idempotent order creation
        payload = {
            "restaurant_id": rest_id,
            "total": 320.5,
            "pickup_lat": 12.97,
            "pickup_lng": 77.59,
            "dropoff_lat": 12.98,
            "dropoff_lng": 77.60,
        }
        r1 = await client.post(
            "/api/orders",
            json=payload,
            headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": idem_key},
        )
        r2 = await client.post(
            "/api/orders",
            json=payload,
            headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": idem_key},
        )
        assert r1.status_code == 201
        assert r2.status_code == 201
        order = r1.json()
        assert order["id"] == r2.json()["id"]
        assert order["status"] == OrderStatus.PLACED
        assert order["total"] == 320.5

        # 2. Cannot accept order via /status without payment
        bad_accept = await client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {rest_token}"},
        )
        assert bad_accept.status_code == 403

        # 3. Illegal transition PLACED -> DELIVERED rejected
        illegal = await client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "DELIVERED"},
            headers={"Authorization": f"Bearer {rest_token}"},
        )
        assert illegal.status_code == 409

        # 4. Payment webhook: forged & expired rejected, valid accepted & idempotent
        evt_body = json.dumps({
            "id": f"evt_{uuid.uuid4()}",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": order["total"]},
        }).encode("utf-8")

        forged = await client.post(
            "/api/payments/webhook",
            content=evt_body,
            headers={"X-Signature": "t=123,v1=deadbeef", "Content-Type": "application/json"},
        )
        assert forged.status_code == 401

        expired = await client.post(
            "/api/payments/webhook",
            content=evt_body,
            headers={
                "X-Signature": sign_webhook(evt_body, ts=int(time.time()) - 600),
                "Content-Type": "application/json",
            },
        )
        assert expired.status_code == 401

        valid = await client.post(
            "/api/payments/webhook",
            content=evt_body,
            headers={"X-Signature": sign_webhook(evt_body), "Content-Type": "application/json"},
        )
        assert valid.status_code == 200
        assert valid.json()["status"] == "processed"

        replay = await client.post(
            "/api/payments/webhook",
            content=evt_body,
            headers={"X-Signature": sign_webhook(evt_body), "Content-Type": "application/json"},
        )
        assert replay.status_code == 200
        assert replay.json()["status"] == "already_processed"

        # 5. Restaurant marks order READY
        ready = await client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "READY"},
            headers={"Authorization": f"Bearer {rest_token}"},
        )
        assert ready.status_code == 200
        assert ready.json()["status"] == OrderStatus.READY

        # 6. AI Support grounded answer
        support = await client.post(
            "/api/support/ask",
            json={"order_id": order["id"], "question": "where is my order and why is it late?"},
            headers={"Authorization": f"Bearer {cust_token}"},
        )
        assert support.status_code == 200
        s_data = support.json()
        assert s_data["status"] == OrderStatus.READY
        assert "tool_get_order_snapshot" in s_data["tools_used"]
        assert "tool_classify_delay" in s_data["tools_used"]
