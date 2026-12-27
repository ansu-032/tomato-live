import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid

import httpx

BASE_URL = "https://tomato-live-1gxk.onrender.com"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"
SEM = asyncio.Semaphore(2)


def sign_webhook(body_bytes: bytes) -> str:
    ts = str(int(time.time()))
    sig = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


async def rider_loop(
    client: httpx.AsyncClient,
    rider: dict,
    stop_event: asyncio.Event,
    delivered_counter: list[int],
) -> None:
    lat = 12.9716 + random.uniform(-0.02, 0.02)
    lng = 77.5946 + random.uniform(-0.02, 0.02)
    headers = {"Authorization": f"Bearer {rider['token']}"}

    while not stop_event.is_set():
        # Move slightly and ping location every ~5s
        lat += random.uniform(-0.001, 0.001)
        lng += random.uniform(-0.001, 0.001)
        try:
            async with SEM:
                await client.post(
                    f"/api/riders/{rider['id']}/location",
                    json={"lat": lat, "lng": lng},
                    headers=headers,
                )

            offers_resp = await client.get(
                f"/api/riders/{rider['id']}/offers",
                headers=headers,
            )
            if offers_resp.status_code == 200:
                for offer in offers_resp.json().get("offers", []):
                    accept_resp = await client.post(
                        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                        headers=headers,
                    )
                    if accept_resp.status_code == 200:
                        order_id = offer["order_id"]
                        await asyncio.sleep(0.5)
                        await client.post(
                            f"/api/orders/{order_id}/status",
                            json={"status": "PICKED_UP"},
                            headers=headers,
                        )
                        await asyncio.sleep(0.5)
                        deliv = await client.post(
                            f"/api/orders/{order_id}/status",
                            json={"status": "DELIVERED"},
                            headers=headers,
                        )
                        if deliv.status_code == 200:
                            delivered_counter[0] += 1
        except httpx.HTTPError:
            pass

        await asyncio.sleep(5.0)


async def main() -> None:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=90.0) as client:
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

        stop_event = asyncio.Event()
        delivered_counter = [0]
        rider_tasks = [
            asyncio.create_task(rider_loop(client, r, stop_event, delivered_counter))
            for r in riders
        ]

        # Give riders a moment to register initial GPS locations
        await asyncio.sleep(1.5)
        print("All 100 riders online and moving")

        # Create 200 orders, pay them, and mark READY
        sem = asyncio.Semaphore(25)

        async def create_and_ready_order(idx: int) -> None:
            async with sem:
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

        try:
            await asyncio.gather(*(create_and_ready_order(i) for i in range(200)))
            print("Created and marked 200 orders READY for dispatch!")

            # Wait up to 90s for riders to deliver orders
            for _ in range(18):
                await asyncio.sleep(5.0)
                print(f"Delivered {delivered_counter[0]}/200 orders...")
                if delivered_counter[0] >= 200:
                    break
        finally:
            stop_event.set()
            await asyncio.gather(*rider_tasks, return_exceptions=True)
        print(f"Simulation complete. Total delivered: {delivered_counter[0]}/200")


if __name__ == "__main__":
    asyncio.run(main())
