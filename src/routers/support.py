from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import CurrentUser, get_current_user
from src.db import get_db
from src.errors import AppError
from src.models import Offer, OfferStatus, Order, OrderStatus
from src.redis_client import estimate_eta_seconds, get_rider_position, haversine_km

router = APIRouter(prefix="/api/support", tags=["support"])


class SupportAskRequest(BaseModel):
    order_id: str
    question: str


async def tool_get_order_snapshot(order_id: str, db: AsyncSession) -> dict:
    """Tool call: fetch real-time order state, rider position, and ETA."""
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found")

    rider_pos = await get_rider_position(order.rider_id) if order.rider_id else None
    eta_seconds = None
    if rider_pos is not None:
        target_lat = order.dropoff_lat if order.status == OrderStatus.PICKED_UP else order.pickup_lat
        target_lng = order.dropoff_lng if order.status == OrderStatus.PICKED_UP else order.pickup_lng
        eta_seconds = estimate_eta_seconds(haversine_km(rider_pos[0], rider_pos[1], target_lat, target_lng))

    return {
        "order_id": order.id,
        "status": order.status,
        "rider_id": order.rider_id,
        "rider_lat": rider_pos[0] if rider_pos else None,
        "rider_lng": rider_pos[1] if rider_pos else None,
        "eta_seconds": eta_seconds,
        "created_at": order.created_at,
        "ready_at": order.ready_at,
        "picked_up_at": order.picked_up_at,
    }


async def tool_classify_delay(snapshot: dict, db: AsyncSession) -> dict:
    """Tool call: classify delay reason for ops based on real timestamps and offers."""
    now = datetime.now(timezone.utc)
    status = snapshot["status"]
    order_id = snapshot["order_id"]

    if status == OrderStatus.DELIVERED:
        return {"delay_reason": "ON_TIME", "detail": "Order has already been delivered."}
    if status == OrderStatus.CANCELLED:
        return {"delay_reason": "CANCELLED", "detail": "Order was cancelled."}
    if status == OrderStatus.PLACED:
        return {"delay_reason": "WAITING_FOR_PAYMENT_OR_ACCEPTANCE", "detail": "Order is still PLACED and awaiting payment/acceptance."}
    if status == OrderStatus.ACCEPTED:
        age_min = (now - snapshot["created_at"]).total_seconds() / 60.0 if snapshot["created_at"] else 0
        if age_min > 15:
            return {"delay_reason": "PREPARATION_DELAY", "detail": f"Restaurant has been preparing for {int(age_min)} minutes."}
        return {"delay_reason": "ON_TIME", "detail": "Restaurant is currently preparing your order."}
    if status == OrderStatus.READY and snapshot["rider_id"] is None:
        offers = (await db.scalars(select(Offer).where(Offer.order_id == order_id))).all()
        if not offers:
            return {"delay_reason": "NO_ONLINE_RIDERS", "detail": "Order is READY, waiting for an available nearby rider."}
        expired_count = sum(1 for o in offers if o.status == OfferStatus.EXPIRED)
        return {"delay_reason": "DISPATCH_DELAY", "detail": f"Order is READY; {expired_count} rider offer(s) expired, searching for next rider."}
    if status in (OrderStatus.READY, OrderStatus.PICKED_UP) and snapshot["rider_id"] is not None:
        eta = snapshot["eta_seconds"]
        eta_str = f"~{max(1, eta // 60)} min" if eta is not None else "unknown"
        return {"delay_reason": "IN_TRANSIT", "detail": f"Rider {snapshot['rider_id']} is assigned (ETA: {eta_str})."}

    return {"delay_reason": "UNKNOWN", "detail": f"Order is in status {status}."}


@router.post("/ask")
async def support_ask(
    body: SupportAskRequest,
    _: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    snapshot = await tool_get_order_snapshot(body.order_id, db)
    delay = await tool_classify_delay(snapshot, db)

    q = body.question.lower()
    if "late" in q or "delay" in q or "why" in q:
        answer = f"Order {snapshot['order_id']} is currently {snapshot['status']}. {delay['detail']}"
    else:
        eta_part = (
            f" Estimated arrival in ~{max(1, snapshot['eta_seconds'] // 60)} min."
            if snapshot["eta_seconds"] is not None
            else ""
        )
        answer = f"Order {snapshot['order_id']} is currently {snapshot['status']}.{eta_part}"

    return {
        "order_id": snapshot["order_id"],
        "status": snapshot["status"],
        "delay_classification": delay["delay_reason"],
        "answer": answer,
        "tools_used": ["tool_get_order_snapshot", "tool_classify_delay"],
    }
