import asyncio
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import select

from src.db import async_session_maker
from src.models import Actor, Offer, OfferStatus, Order, OrderStatus, Role
from src.redis_client import (
    DISPATCH_QUEUE_KEY,
    enqueue_dispatch,
    find_nearby_riders,
    get_redis,
    haversine_km,
    is_rider_online,
)

logger = logging.getLogger("tomato_live.dispatch")

OFFER_TTL_SECONDS = 30
DISPATCH_RADIUS_KM = 10.0
BATCH_PICKUP_MAX_KM = 1.5
BATCH_DROPOFF_MAX_KM = 3.0


async def dispatch_order_once(order_id: str) -> bool:
    """Find the nearest available online rider and create a 30s offer."""
    async with async_session_maker() as db:
        order = await db.get(Order, order_id)
        if order is None or order.status != OrderStatus.READY or order.rider_id is not None:
            return False

        now = datetime.now(timezone.utc)

        # Expire any stale pending offers for this order
        pending_offers = (
            await db.scalars(
                select(Offer).where(
                    Offer.order_id == order_id,
                    Offer.status == OfferStatus.PENDING,
                )
            )
        ).all()

        has_active_offer = False
        for offer in pending_offers:
            if offer.expires_at <= now:
                offer.status = OfferStatus.EXPIRED
            else:
                has_active_offer = True

        if has_active_offer:
            await db.commit()
            return False

        already_offered_ids = set(
            (
                await db.scalars(select(Offer.rider_id).where(Offer.order_id == order_id))
            ).all()
        )

        nearby = await find_nearby_riders(order.pickup_lat, order.pickup_lng, DISPATCH_RADIUS_KM)
        for rider_id, _dist_km in nearby:
            if rider_id in already_offered_ids:
                continue
            if not await is_rider_online(rider_id):
                continue

            rider = await db.get(Actor, rider_id)
            if rider is None or rider.role != Role.RIDER:
                continue
            if rider.capacity is None or rider.active_orders_count >= rider.capacity:
                continue

            # Bonus: 2-order route batching — if rider already has 1 active order,
            # only offer a 2nd order if pickup & dropoff are on a compatible route.
            if rider.active_orders_count == 1:
                active_order = await db.scalar(
                    select(Order).where(
                        Order.rider_id == rider_id,
                        Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
                    )
                )
                if active_order is not None:
                    pickup_dist = haversine_km(
                        active_order.pickup_lat, active_order.pickup_lng,
                        order.pickup_lat, order.pickup_lng,
                    )
                    dropoff_dist = haversine_km(
                        active_order.dropoff_lat, active_order.dropoff_lng,
                        order.dropoff_lat, order.dropoff_lng,
                    )
                    if pickup_dist > BATCH_PICKUP_MAX_KM or dropoff_dist > BATCH_DROPOFF_MAX_KM:
                        continue

            offer = Offer(
                order_id=order_id,
                rider_id=rider_id,
                status=OfferStatus.PENDING,
                expires_at=now + timedelta(seconds=OFFER_TTL_SECONDS),
            )
            db.add(offer)
            await db.commit()
            logger.info("Offered order %s to rider %s", order_id, rider_id)
            return True

        await db.commit()
        return False


async def _expire_and_requeue_loop(stop_event: asyncio.Event) -> None:
    """Periodically check for expired pending offers and re-enqueue their orders."""
    while not stop_event.is_set():
        try:
            now = datetime.now(timezone.utc)
            async with async_session_maker() as db:
                expired = (
                    await db.scalars(
                        select(Offer).where(
                            Offer.status == OfferStatus.PENDING,
                            Offer.expires_at <= now,
                        )
                    )
                ).all()
                order_ids = {offer.order_id for offer in expired}
                for offer in expired:
                    offer.status = OfferStatus.EXPIRED
                if expired:
                    await db.commit()
                    for oid in order_ids:
                        await enqueue_dispatch(oid)
        except Exception:
            logger.exception("Error in offer expiration loop")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


async def run_dispatch_worker(stop_event: asyncio.Event) -> None:
    """Background worker consuming order IDs from Redis dispatch queue."""
    expiry_task = asyncio.create_task(_expire_and_requeue_loop(stop_event))
    r = get_redis()
    try:
        while not stop_event.is_set():
            try:
                item = await r.brpop(DISPATCH_QUEUE_KEY, timeout=1)
                if item is None:
                    continue
                _, order_id = item
                await dispatch_order_once(order_id)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in dispatch worker")
                await asyncio.sleep(1.0)
    finally:
        expiry_task.cancel()
        await asyncio.gather(expiry_task, return_exceptions=True)
