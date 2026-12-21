from fastapi import FastAPI

from src.errors import register_error_handlers
from src.middleware import register_middleware
from src.routers import eval as eval_router
from src.routers import orders as orders_router

# Toggle JWT verification on/off for local testing
AUTH_VERIFICATION_ENABLED = True

app = FastAPI(title="Tomato Live", version="0.1.0", docs_url="/docs")
register_middleware(app)
register_error_handlers(app)
app.include_router(eval_router.router)
app.include_router(orders_router.router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
