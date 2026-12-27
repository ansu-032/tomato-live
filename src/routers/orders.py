import asyncio
from datetime import datetime, timezone
import json

from fastapi import APIRouter, Depends, Header
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import CurrentUser, get_current_user, require_role
from src.db import get_db
from src.errors import AppError
from src.models import Actor, Order, OrderStatus, Role
from src.redis_client import (
    enqueue_dispatch,
    estimate_eta_seconds,
    get_redis,
    get_rider_position,
    haversine_km,
    order_track_channel,
    publish_tracking_event,
)
from src.state_machine import validate_transition

router = APIRouter(prefix="/api/orders", tags=["orders"])


class CreateOrderRequest(BaseModel):
    restaurant_id: str
    total: float = Field(gt=0)
    pickup_lat: float
    pickup_lng: float
    dropoff_lat: float
    dropoff_lng: float


class UpdateOrderStatusRequest(BaseModel):
    status: OrderStatus


def serialize_order(order: Order) -> dict:
    return {
        "id": order.id,
        "customer_id": order.customer_id,
        "restaurant_id": order.restaurant_id,
        "rider_id": order.rider_id,
        "status": order.status,
        "total": order.total,
        "pickup_lat": order.pickup_lat,
        "pickup_lng": order.pickup_lng,
        "dropoff_lat": order.dropoff_lat,
        "dropoff_lng": order.dropoff_lng,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "updated_at": order.updated_at.isoformat() if order.updated_at else None,
    }


@router.post("", status_code=201)
async def create_order(
    body: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(require_role(Role.CUSTOMER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not idempotency_key:
        raise AppError(400, "MISSING_IDEMPOTENCY_KEY", "Idempotency-Key header is required")

    existing = await db.scalar(select(Order).where(Order.idempotency_key == idempotency_key))
    if existing is not None:
        return serialize_order(existing)

    order = Order(
        customer_id=user.id,
        restaurant_id=body.restaurant_id,
        status=OrderStatus.PLACED,
        total=body.total,
        idempotency_key=idempotency_key,
        pickup_lat=body.pickup_lat,
        pickup_lng=body.pickup_lng,
        dropoff_lat=body.dropoff_lat,
        dropoff_lng=body.dropoff_lng,
    )
    db.add(order)

    for actor_id in (user.id, body.restaurant_id):
        actor = await db.get(Actor, actor_id)
        if actor is not None:
            actor.active_orders_count += 1

    await db.commit()
    await db.refresh(order)
    return serialize_order(order)


@router.get("/{order_id}")
async def get_order(
    order_id: str,
    _: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found")
    return serialize_order(order)


@router.post("/{order_id}/status")
async def update_order_status(
    order_id: str,
    body: UpdateOrderStatusRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found")

    new_status = validate_transition(order.status, body.status)

    if user.role != Role.ADMIN:
        if new_status == OrderStatus.ACCEPTED:
            raise AppError(403, "PAYMENT_REQUIRED", "Order can only be accepted after payment succeeds")
        elif new_status == OrderStatus.READY:
            if user.role != Role.RESTAURANT or user.id != order.restaurant_id:
                raise AppError(403, "FORBIDDEN", "Only the order's restaurant can mark it READY")
        elif new_status in (OrderStatus.PICKED_UP, OrderStatus.DELIVERED):
            if user.role != Role.RIDER or user.id != order.rider_id:
                raise AppError(403, "FORBIDDEN", f"Only the assigned rider can mark order {new_status}")
        elif new_status == OrderStatus.CANCELLED:
            is_cust = user.role == Role.CUSTOMER and user.id == order.customer_id and order.status in (OrderStatus.PLACED, OrderStatus.ACCEPTED)
            is_rest = user.role == Role.RESTAURANT and user.id == order.restaurant_id
            if not (is_cust or is_rest):
                raise AppError(403, "FORBIDDEN", "You are not permitted to cancel this order")

    now = datetime.now(timezone.utc)
    order.status = new_status

    if new_status == OrderStatus.READY:
        order.ready_at = now
    elif new_status == OrderStatus.PICKED_UP:
        order.picked_up_at = now
    elif new_status == OrderStatus.DELIVERED:
        order.delivered_at = now

    if new_status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED):
        for actor_id in (order.customer_id, order.restaurant_id, order.rider_id):
            if actor_id:
                actor = await db.get(Actor, actor_id)
                if actor is not None and actor.active_orders_count > 0:
                    actor.active_orders_count -= 1

    await db.commit()
    await db.refresh(order)

    if new_status == OrderStatus.READY:
        await enqueue_dispatch(order.id)

    await publish_tracking_event(
        order.id,
        {
            "order_id": order.id,
            "status": order.status,
            "rider_id": order.rider_id,
        },
    )
    return serialize_order(order)


@router.get("/{order_id}/track")
async def track_order(
    order_id: str,
    _: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found")

    rider_pos = await get_rider_position(order.rider_id) if order.rider_id else None
    eta_seconds = None
    if rider_pos is not None:
        target_lat = order.dropoff_lat if order.status == OrderStatus.PICKED_UP else order.pickup_lat
        target_lng = order.dropoff_lng if order.status == OrderStatus.PICKED_UP else order.pickup_lng
        eta_seconds = estimate_eta_seconds(haversine_km(rider_pos[0], rider_pos[1], target_lat, target_lng))

    initial_event = {
        "order_id": order.id,
        "status": order.status,
        "rider_id": order.rider_id,
        "rider_lat": rider_pos[0] if rider_pos else None,
        "rider_lng": rider_pos[1] if rider_pos else None,
        "eta_seconds": eta_seconds,
    }

    async def event_stream():
        yield f"data: {json.dumps(initial_event)}\n\n"
        r = get_redis()
        pubsub = r.pubsub()
        await pubsub.subscribe(order_track_channel(order_id))
        try:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg.get("data"):
                    yield f"data: {msg['data']}\n\n"
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            pass
        finally:
            await pubsub.unsubscribe(order_track_channel(order_id))
            await pubsub.aclose()

    return StreamingResponse(event_stream(), media_type="text/event-stream")
