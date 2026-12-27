from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import CurrentUser, require_role
from src.db import get_db
from src.errors import AppError
from src.models import Actor, Offer, OfferStatus, Order, OrderStatus, Role
from src.redis_client import (
    estimate_eta_seconds,
    haversine_km,
    publish_tracking_event,
    update_rider_location,
)

router = APIRouter(prefix="/api/riders", tags=["riders"])


class LocationPingRequest(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lng: float = Field(ge=-180.0, le=180.0)


@router.post("/{rider_id}/location")
async def post_rider_location(
    rider_id: str,
    body: LocationPingRequest,
    user: CurrentUser = Depends(require_role(Role.RIDER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str | float]:
    if user.role == Role.RIDER and user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "Riders can only update their own location")

    rider = await db.get(Actor, rider_id)
    if rider is None or rider.role != Role.RIDER:
        raise AppError(404, "RIDER_NOT_FOUND", f"Rider {rider_id} not found")

    rider.lat = body.lat
    rider.lng = body.lng
    await db.commit()

    await update_rider_location(rider_id, body.lat, body.lng)

    # Publish live location + ETA to all active orders assigned to this rider
    active_orders = (
        await db.scalars(
            select(Order).where(
                Order.rider_id == rider_id,
                Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
            )
        )
    ).all()

    for order in active_orders:
        target_lat = order.dropoff_lat if order.status == OrderStatus.PICKED_UP else order.pickup_lat
        target_lng = order.dropoff_lng if order.status == OrderStatus.PICKED_UP else order.pickup_lng
        dist_km = haversine_km(body.lat, body.lng, target_lat, target_lng)
        await publish_tracking_event(
            order.id,
            {
                "order_id": order.id,
                "status": order.status,
                "rider_id": rider_id,
                "rider_lat": body.lat,
                "rider_lng": body.lng,
                "eta_seconds": estimate_eta_seconds(dist_km),
            },
        )

    return {"status": "ok", "rider_id": rider_id, "lat": body.lat, "lng": body.lng}


@router.get("/{rider_id}/offers")
async def get_rider_offers(
    rider_id: str,
    user: CurrentUser = Depends(require_role(Role.RIDER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> dict[str, list[dict[str, str]]]:
    if user.role == Role.RIDER and user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "Riders can only view their own offers")

    now = datetime.now(timezone.utc)
    offers = (
        await db.scalars(
            select(Offer).where(
                Offer.rider_id == rider_id,
                Offer.status == OfferStatus.PENDING,
                Offer.expires_at > now,
            )
        )
    ).all()

    return {
        "offers": [
            {"offer_id": offer.id, "order_id": offer.order_id}
            for offer in offers
        ]
    }


@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(
    rider_id: str,
    offer_id: str,
    user: CurrentUser = Depends(require_role(Role.RIDER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    if user.role == Role.RIDER and user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "Riders can only accept their own offers")

    now = datetime.now(timezone.utc)

    # Read offer first to get order_id without acquiring a row lock yet
    offer = await db.scalar(
        select(Offer).where(Offer.id == offer_id, Offer.rider_id == rider_id)
    )
    if offer is None:
        raise AppError(404, "OFFER_NOT_FOUND", f"Offer {offer_id} not found")

    # Lock Order FIRST to establish a strict lock hierarchy and prevent deadlocks
    order = await db.scalar(select(Order).where(Order.id == offer.order_id).with_for_update())
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    # Re-read offer under lock after Order is locked
    offer = await db.scalar(
        select(Offer).where(Offer.id == offer_id, Offer.rider_id == rider_id).with_for_update()
    )
    if offer is None:
        raise AppError(404, "OFFER_NOT_FOUND", f"Offer {offer_id} not found")
    if offer.status != OfferStatus.PENDING:
        raise AppError(409, "OFFER_NOT_PENDING", f"Offer is already {offer.status}")
    if offer.expires_at <= now:
        offer.status = OfferStatus.EXPIRED
        await db.commit()
        raise AppError(409, "OFFER_EXPIRED", "Offer has expired")

    if order.rider_id is not None:
        offer.status = OfferStatus.CANCELLED
        await db.commit()
        raise AppError(409, "ORDER_ALREADY_ASSIGNED", "Order is already assigned to another rider")

    rider = await db.scalar(select(Actor).where(Actor.id == rider_id).with_for_update())
    if rider is None or rider.role != Role.RIDER:
        raise AppError(404, "RIDER_NOT_FOUND", "Rider not found")
    if rider.active_orders_count >= rider.capacity:
        raise AppError(409, "RIDER_AT_CAPACITY", "Rider has reached maximum capacity")

    offer.status = OfferStatus.ACCEPTED
    order.rider_id = rider_id
    rider.active_orders_count += 1

    # Cancel any other pending offers for this order
    other_offers = (
        await db.scalars(
            select(Offer).where(
                Offer.order_id == order.id,
                Offer.id != offer.id,
                Offer.status == OfferStatus.PENDING,
            )
        )
    ).all()
    for other in other_offers:
        other.status = OfferStatus.CANCELLED

    await db.commit()

    await publish_tracking_event(
        order.id,
        {
            "order_id": order.id,
            "status": order.status,
            "rider_id": rider_id,
            "rider_lat": rider.lat,
            "rider_lng": rider.lng,
            "eta_seconds": estimate_eta_seconds(
                haversine_km(rider.lat, rider.lng, order.pickup_lat, order.pickup_lng)
            )
            if rider.lat is not None and rider.lng is not None
            else None,
        },
    )

    return {"status": "accepted", "offer_id": offer.id, "order_id": order.id, "rider_id": rider_id}
