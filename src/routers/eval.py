from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import create_access_token
from src.config import settings
from src.db import get_db
from src.errors import AppError
from src.models import Actor, Role

router = APIRouter(prefix="/api/eval", tags=["eval"])


class NearLocation(BaseModel):
    lat: float
    lng: float


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=100)
    customers: int = Field(default=0, ge=0, le=500)
    near: NearLocation
    rider_capacity: int = Field(default=2, ge=1, le=20)


@router.post("/actors")
async def create_eval_actors(
    body: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not settings.enable_eval_hooks:
        raise AppError(404, "NOT_FOUND", "Eval hooks are disabled")

    riders_out = []
    restaurants_out = []
    customers_out = []

    for i in range(body.riders):
        actor = Actor(
            role=Role.RIDER,
            name=f"eval-rider-{i + 1}",
            lat=body.near.lat,
            lng=body.near.lng,
            capacity=body.rider_capacity,
        )
        db.add(actor)
        await db.flush()
        riders_out.append({
            "id": actor.id,
            "token": create_access_token(actor.id, Role.RIDER),
            "capacity": actor.capacity,
        })

    for i in range(body.restaurants):
        actor = Actor(
            role=Role.RESTAURANT,
            name=f"eval-restaurant-{i + 1}",
            lat=body.near.lat,
            lng=body.near.lng,
        )
        db.add(actor)
        await db.flush()
        restaurants_out.append({
            "id": actor.id,
            "token": create_access_token(actor.id, Role.RESTAURANT),
        })

    for i in range(body.customers):
        actor = Actor(
            role=Role.CUSTOMER,
            name=f"eval-customer-{i + 1}",
        )
        db.add(actor)
        await db.flush()
        customers_out.append({
            "id": actor.id,
            "token": create_access_token(actor.id, Role.CUSTOMER),
        })

    await db.commit()
    return {
        "riders": riders_out,
        "restaurants": restaurants_out,
        "customers": customers_out,
    }
