import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.db import async_session_maker
from src.main import app
from src.models import Actor, Offer, OfferStatus, Order, OrderStatus, Role
from src.auth import create_access_token


@pytest.mark.asyncio
async def test_parallel_accept_same_order_only_one_wins():
    """Two riders racing to accept offers for the same order: exactly one succeeds."""
    async with async_session_maker() as db:
        customer = Actor(role=Role.CUSTOMER, name="c1")
        restaurant = Actor(role=Role.RESTAURANT, name="rest1", lat=12.97, lng=77.59)
        rider1 = Actor(role=Role.RIDER, name="r1", lat=12.97, lng=77.59, capacity=2)
        rider2 = Actor(role=Role.RIDER, name="r2", lat=12.97, lng=77.59, capacity=2)
        db.add_all([customer, restaurant, rider1, rider2])
        await db.flush()

        order = Order(
            customer_id=customer.id,
            restaurant_id=restaurant.id,
            status=OrderStatus.READY,
            total=250.0,
            idempotency_key=f"race-order-{order_ts()}",
            pickup_lat=12.97,
            pickup_lng=77.59,
            dropoff_lat=12.98,
            dropoff_lng=77.60,
        )
        db.add(order)
        await db.flush()

        exp = datetime.now(timezone.utc) + timedelta(seconds=30)
        offer1 = Offer(order_id=order.id, rider_id=rider1.id, status=OfferStatus.PENDING, expires_at=exp)
        offer2 = Offer(order_id=order.id, rider_id=rider2.id, status=OfferStatus.PENDING, expires_at=exp)
        db.add_all([offer1, offer2])
        await db.commit()

        t1 = create_access_token(rider1.id, Role.RIDER)
        t2 = create_access_token(rider2.id, Role.RIDER)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1, r2 = await asyncio.gather(
            client.post(
                f"/api/riders/{rider1.id}/offers/{offer1.id}/accept",
                headers={"Authorization": f"Bearer {t1}"},
            ),
            client.post(
                f"/api/riders/{rider2.id}/offers/{offer2.id}/accept",
                headers={"Authorization": f"Bearer {t2}"},
            ),
        )

    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [200, 409]


def order_ts() -> str:
    return str(datetime.now(timezone.utc).timestamp())
