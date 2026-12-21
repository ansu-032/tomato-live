from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import CurrentUser, get_current_user, require_role
from src.db import get_db
from src.errors import AppError
from src.models import Order, OrderStatus, Role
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
    _: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found")

    new_status = validate_transition(order.status, body.status)
    now = datetime.now(timezone.utc)
    order.status = new_status

    if new_status == OrderStatus.READY:
        order.ready_at = now
    elif new_status == OrderStatus.PICKED_UP:
        order.picked_up_at = now
    elif new_status == OrderStatus.DELIVERED:
        order.delivered_at = now

    await db.commit()
    await db.refresh(order)
    return serialize_order(order)
