import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import visit_service
from app.db import get_session
from app.deps import require_role
from app.models import Role, TriageAssessment, User
from app.queue import QueueService
from app.redis_client import get_queues
from app.schemas import AssessmentOut, CheckInIn, CheckInOut, OverrideIn, OverrideOut
from app.triage import TriageInputError

router = APIRouter(prefix="/visits", tags=["visits"])
staff = require_role(Role.NURSE, Role.DOCTOR, Role.ADMIN)
clinical = require_role(Role.NURSE, Role.DOCTOR)


@router.post("/check-in", response_model=CheckInOut, status_code=status.HTTP_201_CREATED)
async def check_in(
    body: CheckInIn,
    user: User = Depends(staff),
    session: AsyncSession = Depends(get_session),
    queues: QueueService = Depends(get_queues),
):
    try:
        return await visit_service.check_in(session, queues, body, user)
    except TriageInputError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))


@router.post("/{visit_id}/override", response_model=OverrideOut)
async def override_priority(
    visit_id: uuid.UUID,
    body: OverrideIn,
    user: User = Depends(clinical),
    session: AsyncSession = Depends(get_session),
    queues: QueueService = Depends(get_queues),
):
    """Change a waiting patient's ESI level. A reason is required and everything is audited."""
    try:
        return await visit_service.override(session, queues, visit_id, body, user)
    except visit_service.NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except visit_service.ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))
    except visit_service.ForbiddenError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))


@router.get("/{visit_id}/history", response_model=list[AssessmentOut])
async def visit_history(
    visit_id: uuid.UUID,
    _user: User = Depends(staff),
    session: AsyncSession = Depends(get_session),
):
    """Every triage decision for a visit, oldest first: the automatic result and each override."""
    rows = (
        await session.execute(
            select(TriageAssessment).where(TriageAssessment.visit_id == visit_id)
            .order_by(TriageAssessment.created_at)
        )
    ).scalars().all()
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Visit not found")
    return [
        AssessmentOut(esi_level=r.esi_level, source=r.source.value, explanation=r.explanation,
                      created_by=r.created_by, created_at=r.created_at)
        for r in rows
    ]
