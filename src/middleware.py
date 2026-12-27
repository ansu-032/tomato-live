import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.errors import error_payload
from src.redis_client import get_redis

logger = logging.getLogger("tomato_live")

RATE_LIMIT_MAX_REQUESTS = 600
RATE_LIMIT_WINDOW_SECONDS = 60


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Attach X-Request-ID to every request/response and log latency."""

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        start = time.perf_counter()

        response = await call_next(request)

        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "%s %s -> %s (%.2f ms) [req_id=%s]",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
            request_id,
        )
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Redis-backed fixed-window rate limiter per client IP."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in ("/health", "/docs", "/openapi.json") or path.startswith("/api/eval"):
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        window = int(time.time() // RATE_LIMIT_WINDOW_SECONDS)
        key = f"ratelimit:{client_ip}:{window}"

        try:
            r = get_redis()
            count = await r.incr(key)
            if count == 1:
                await r.expire(key, RATE_LIMIT_WINDOW_SECONDS)
            if count > RATE_LIMIT_MAX_REQUESTS:
                return JSONResponse(
                    status_code=429,
                    content=error_payload("RATE_LIMITED", "Too many requests, please slow down"),
                    headers={"Retry-After": str(RATE_LIMIT_WINDOW_SECONDS)},
                )
        except Exception:
            # Fail open if Redis is unavailable
            pass

        return await call_next(request)


def register_middleware(app: FastAPI) -> None:
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
