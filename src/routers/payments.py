import hashlib
import hmac
import json
import time

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db import get_db
from src.errors import AppError
from src.models import Order, OrderStatus, PaymentEvent
from src.state_machine import validate_transition

router = APIRouter(prefix="/api/payments", tags=["payments"])


class PaymentData(BaseModel):
    order_id: str
    amount: float


class PaymentWebhookPayload(BaseModel):
    id: str
    type: str
    data: PaymentData


def verify_webhook_signature(raw_body: bytes, signature_header: str | None) -> None:
    if not signature_header:
        raise AppError(401, "MISSING_SIGNATURE", "X-Signature header is required")

    parts = {}
    for item in signature_header.split(","):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            parts[k] = v

    timestamp = parts.get("t")
    v1_sig = parts.get("v1")
    if not timestamp or not v1_sig:
        raise AppError(401, "INVALID_SIGNATURE", "Malformed X-Signature header")

    try:
        ts_int = int(timestamp)
    except ValueError as exc:
        raise AppError(401, "INVALID_SIGNATURE", "Invalid webhook timestamp") from exc

    if abs(time.time() - ts_int) > 300:
        raise AppError(401, "INVALID_SIGNATURE", "Webhook timestamp outside tolerance window")

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        settings.webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, v1_sig):
        raise AppError(401, "INVALID_SIGNATURE", "Webhook signature verification failed")


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    raw_body = await request.body()
    verify_webhook_signature(raw_body, x_signature)

    try:
        payload = PaymentWebhookPayload.model_validate(json.loads(raw_body))
    except Exception as exc:
        raise AppError(400, "INVALID_PAYLOAD", "Invalid webhook JSON payload") from exc

    existing = await db.scalar(
        select(PaymentEvent).where(PaymentEvent.event_id == payload.id)
    )
    if existing is not None:
        return {"status": "already_processed", "order_id": existing.order_id}

    order = await db.get(Order, payload.data.order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", f"Order {payload.data.order_id} not found")

    event = PaymentEvent(
        event_id=payload.id,
        order_id=order.id,
        event_type=payload.type,
        amount=payload.data.amount,
    )
    db.add(event)

    if payload.type == "payment.succeeded" and order.status == OrderStatus.PLACED:
        order.status = validate_transition(order.status, OrderStatus.ACCEPTED)

    await db.commit()
    return {"status": "processed", "order_id": order.id}
