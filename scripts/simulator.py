import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid

import httpx

BASE_URL = "http://127.0.0.1:8000"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def sign_webhook(body_bytes: bytes) -> str:
    ts = str(int(time.time()))
    sig = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


async def main() -> None:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0) as client:
        resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": 100,
                "restaurants": 10,
                "customers": 50,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
        resp.raise_for_status()
        actors = resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        print(f"Created {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")

        # Send initial GPS pings for all 100 riders
        async def ping_rider(r: dict):
            lat = 12.9716 + random.uniform(-0.02, 0.02)
            lng = 77.5946 + random.uniform(-0.02, 0.02)
            await client.post(
                f"/api/riders/{r['id']}/location",
                json={"lat": lat, "lng": lng},
                headers={"Authorization": f"Bearer {r['token']}"},
            )

        await asyncio.gather(*(ping_rider(r) for r in riders))
        print("All 100 riders online")

        # Create 200 orders, pay them, and mark READY
        async def create_and_ready_order(idx: int):
            cust = random.choice(customers)
            rest = random.choice(restaurants)
            order_resp = await client.post(
                "/api/orders",
                json={
                    "restaurant_id": rest["id"],
                    "total": round(random.uniform(150, 800), 2),
                    "pickup_lat": 12.9716,
                    "pickup_lng": 77.5946,
                    "dropoff_lat": 12.9816 + random.uniform(-0.01, 0.01),
                    "dropoff_lng": 77.6046 + random.uniform(-0.01, 0.01),
                },
                headers={
                    "Authorization": f"Bearer {cust['token']}",
                    "Idempotency-Key": f"sim-{idx}-{uuid.uuid4()}",
                },
            )
            order_resp.raise_for_status()
            order = order_resp.json()

            webhook_body = json.dumps({
                "id": f"evt_{uuid.uuid4()}",
                "type": "payment.succeeded",
                "data": {"order_id": order["id"], "amount": order["total"]},
            }).encode("utf-8")
            await client.post(
                "/api/payments/webhook",
                content=webhook_body,
                headers={"X-Signature": sign_webhook(webhook_body), "Content-Type": "application/json"},
            )

            await client.post(
                f"/api/orders/{order['id']}/status",
                json={"status": "READY"},
                headers={"Authorization": f"Bearer {rest['token']}"},
            )

        await asyncio.gather(*(create_and_ready_order(i) for i in range(200)))
        print("Created and marked 200 orders READY for dispatch!")


if __name__ == "__main__":
    asyncio.run(main())
