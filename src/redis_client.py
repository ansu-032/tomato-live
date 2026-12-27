import json
import math
from typing import Any

import redis.asyncio as redis

from src.config import settings

RIDER_GEO_KEY = "riders:geo"
DISPATCH_QUEUE_KEY = "dispatch:queue"
RIDER_HEARTBEAT_TTL_SECONDS = 60

_redis_client: redis.Redis | None = None


def get_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=10,
            socket_timeout=10,
        )
    return _redis_client


async def close_redis() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


def rider_alive_key(rider_id: str) -> str:
    return f"rider:alive:{rider_id}"


def order_track_channel(order_id: str) -> str:
    return f"order:track:{order_id}"


async def update_rider_location(rider_id: str, lat: float, lng: float) -> None:
    r = get_redis()
    pipe = r.pipeline()
    pipe.geoadd(RIDER_GEO_KEY, (lng, lat, rider_id))
    pipe.set(rider_alive_key(rider_id), "1", ex=RIDER_HEARTBEAT_TTL_SECONDS)
    await pipe.execute()


async def is_rider_online(rider_id: str) -> bool:
    r = get_redis()
    return bool(await r.exists(rider_alive_key(rider_id)))


async def find_nearby_riders(lat: float, lng: float, radius_km: float = 10.0) -> list[tuple[str, float]]:
    """Return list of (rider_id, distance_km) sorted nearest-first."""
    r = get_redis()
    results = await r.geosearch(
        RIDER_GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        withdist=True,
        sort="ASC",
    )
    return [(member, float(dist)) for member, dist in results]


async def get_rider_position(rider_id: str) -> tuple[float, float] | None:
    r = get_redis()
    pos = await r.geopos(RIDER_GEO_KEY, rider_id)
    if pos and pos[0] is not None:
        lng, lat = pos[0]
        return float(lat), float(lng)
    return None


async def enqueue_dispatch(order_id: str) -> None:
    r = get_redis()
    await r.lpush(DISPATCH_QUEUE_KEY, order_id)


async def publish_tracking_event(order_id: str, payload: dict[str, Any]) -> None:
    r = get_redis()
    await r.publish(order_track_channel(order_id), json.dumps(payload))


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r_earth = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * r_earth * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimate_eta_seconds(distance_km: float, speed_kmh: float = 25.0) -> int:
    if distance_km <= 0:
        return 0
    return max(30, int((distance_km / speed_kmh) * 3600))
