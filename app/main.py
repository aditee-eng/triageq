import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from pathlib import Path

from fastapi import FastAPI, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import text

from app import visit_service
from app.config import settings
from app.db import SessionLocal, engine
from app.queue import QueueService
from app.redis_client import redis_client
from app.routers import audit, auth, queues, triage, users, visits


log = logging.getLogger(__name__)


async def reconcile_once(session_factory, redis) -> dict[str, int]:
    async with session_factory() as session:
        return await visit_service.reconcile(session, QueueService(redis))


async def reconcile_forever(session_factory, redis, interval: float) -> None:
    """Redis can restart empty, or miss a write, while the API keeps running. Reconcile is
    idempotent, so repeating it bounds how long a waiting patient can be out of the queue."""
    while True:
        await asyncio.sleep(interval)
        try:
            stats = await reconcile_once(session_factory, redis)
            if any(stats.values()):
                log.warning("queue repaired: %s", stats)
        except Exception:
            log.exception("periodic reconcile failed; retrying in %ss", interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Redis may have restarted empty: rebuild queues from Postgres before serving traffic
    try:
        stats = await reconcile_once(SessionLocal, redis_client)
        log.info("queue reconcile on startup: %s", stats)
    except Exception:
        log.exception("startup reconcile failed; will retry")
    task = asyncio.create_task(
        reconcile_forever(SessionLocal, redis_client, settings.reconcile_interval_seconds)
    )
    yield
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    await redis_client.aclose()
    await engine.dispose()


app = FastAPI(title="TriageQ", version="0.1.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(visits.router)
app.include_router(queues.router)
app.include_router(audit.router)
app.include_router(triage.router)

STATIC = Path(__file__).parent / "static"


@app.get("/dashboard", include_in_schema=False)
async def dashboard():
    # The page itself holds no patient data; every API call it makes requires a login.
    return FileResponse(STATIC / "dashboard.html", headers={"Cache-Control": "no-store"})


@app.get("/health")
async def health(response: Response):
    checks = {"postgres": "ok", "redis": "ok"}

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        checks["postgres"] = "down"

    try:
        await redis_client.ping()
    except Exception:
        checks["redis"] = "down"

    healthy = all(v == "ok" for v in checks.values())
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if healthy else "degraded", **checks}
