import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.dispatch import run_dispatch_worker
from src.errors import register_error_handlers
from src.middleware import register_middleware
from src.redis_client import close_redis
from src.routers import eval as eval_router
from src.routers import orders as orders_router
from src.routers import payments as payments_router
from src.routers import riders as riders_router
from src.routers import support as support_router

# Toggle JWT verification on/off for local testing
AUTH_VERIFICATION_ENABLED = True


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(run_dispatch_worker(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        await asyncio.gather(worker_task, return_exceptions=True)
        await close_redis()


app = FastAPI(title="Tomato Live", version="0.1.0", docs_url="/docs", lifespan=lifespan)
register_middleware(app)
register_error_handlers(app)


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(eval_router.router)
app.include_router(orders_router.router)
app.include_router(payments_router.router)
app.include_router(riders_router.router)
app.include_router(support_router.router)
