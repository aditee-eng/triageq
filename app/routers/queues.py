from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import visit_service
from app.db import get_session, get_session_factory
from app.deps import require_role
from app.models import Department, Role, User
from app.queue import QueueService
from app.redis_client import get_queues, get_redis
from app.schemas import CalledVisit, QueueEntry, QueueSummary, ReconcileOut
from app.stream import queue_event_stream

router = APIRouter(prefix="/queues", tags=["queues"])
staff = require_role(Role.NURSE, Role.DOCTOR, Role.ADMIN)
admin_only = require_role(Role.ADMIN)


async def _dept_or_404(session: AsyncSession, code: str):
    dept = await visit_service.get_department(session, code)
    if dept is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown department")
    return dept


@router.get("", response_model=list[QueueSummary])
async def list_queues(
    _user: User = Depends(staff),
    session: AsyncSession = Depends(get_session),
    queues: QueueService = Depends(get_queues),
):
    depts = (await session.execute(select(Department).order_by(Department.name))).scalars().all()
    return [QueueSummary(code=d.code, name=d.name, length=await queues.length(d.code)) for d in depts]


@router.get("/{dept_code}", response_model=list[QueueEntry])
async def view_queue(
    dept_code: str,
    limit: int = 100,
    _user: User = Depends(staff),
    session: AsyncSession = Depends(get_session),
    queues: QueueService = Depends(get_queues),
):
    dept = await _dept_or_404(session, dept_code)
    return await visit_service.queue_entries(session, queues, dept.code, min(max(limit, 1), 500))


@router.get("/{dept_code}/stream")
async def stream_queue(
    dept_code: str,
    request: Request,
    _user: User = Depends(staff),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    factory=Depends(get_session_factory),
):
    """Live queue over Server-Sent Events (one full snapshot per change)."""
    code = (await _dept_or_404(session, dept_code)).code
    await session.rollback()  # release this request's DB connection; the stream opens its own briefly

    async def snapshot() -> dict:
        async with factory() as s:
            qs = QueueService(redis)
            entries = await visit_service.queue_entries(s, qs, code, 200)
            return {
                "department": code,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "length": await qs.length(code),
                "entries": [e.model_dump(mode="json") for e in entries],
            }

    async def events():
        async for chunk in queue_event_stream(redis, code, snapshot):
            if await request.is_disconnected():
                break
            yield chunk

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{dept_code}/call-next", response_model=CalledVisit,
             responses={204: {"description": "Queue is empty"}})
async def call_next(
    dept_code: str,
    user: User = Depends(require_role(Role.NURSE, Role.DOCTOR)),
    session: AsyncSession = Depends(get_session),
    queues: QueueService = Depends(get_queues),
):
    dept = await _dept_or_404(session, dept_code)
    visit = await visit_service.call_next(session, queues, dept, user)
    if visit is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return CalledVisit(
        visit_id=visit.id, uhid=visit.patient.uhid, patient_name=visit.patient.full_name,
        esi_level=visit_service.current_level(visit), chief_complaint=visit.chief_complaint,
        waited_minutes=visit_service.minutes_since(visit.checked_in_at),
    )


@router.post("/admin/reconcile", response_model=ReconcileOut)
async def reconcile(
    _admin: User = Depends(admin_only),
    session: AsyncSession = Depends(get_session),
    queues: QueueService = Depends(get_queues),
):
    return await visit_service.reconcile(session, queues)
