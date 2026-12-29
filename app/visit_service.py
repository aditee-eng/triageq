"""Check-in, call-next and reconcile. Postgres is the source of truth; Redis is rebuildable."""
import logging
import uuid
from datetime import datetime, timezone

from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    AuditLog,
    Department,
    Patient,
    Role,
    TriageAssessment,
    TriageSource,
    User,
    Visit,
    VisitStatus,
)
from app.queue import QueueService, score_for
from app.schemas import CheckInIn, CheckInOut, OverrideIn, OverrideOut, PatientIn, QueueEntry
from app.triage import PatientInput, Vitals, triage

log = logging.getLogger(__name__)


def epoch(dt: datetime) -> float:
    """SQLite returns naive datetimes; treat them as UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def current_level(visit: Visit) -> int:
    return visit.assessments[-1].esi_level  # relationship is ordered by created_at


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


class ForbiddenError(Exception):
    pass


def minutes_since(dt: datetime) -> int:
    return max(0, int((datetime.now(timezone.utc).timestamp() - epoch(dt)) // 60))


async def get_department(session: AsyncSession, code: str) -> Department | None:
    return (await session.execute(select(Department).where(Department.code == code))).scalar_one_or_none()


async def get_or_create_patient(session: AsyncSession, data: PatientIn) -> Patient:
    """An existing UHID keeps its stored demographics. Must be the first write of the
    transaction: losing a race to create the same UHID rolls the session back."""
    by_uhid = select(Patient).where(Patient.uhid == data.uhid)
    patient = (await session.execute(by_uhid)).scalar_one_or_none()
    if patient is not None:
        return patient
    patient = Patient(**data.model_dump())
    session.add(patient)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        patient = (await session.execute(by_uhid)).scalar_one_or_none()
        if patient is None:  # some other constraint failed
            raise
    return patient


async def check_in(session: AsyncSession, queues: QueueService, body: CheckInIn, actor: User) -> CheckInOut:
    now = datetime.now(timezone.utc)
    actor_id = actor.id  # read now: a rollback below expires loaded ORM objects
    age = (now.date() - body.patient.date_of_birth).days / 365.25
    result = triage(
        PatientInput(age, tuple(body.symptoms), Vitals(**body.vitals.model_dump()), body.pain_score)
    )  # raises TriageInputError on impossible input

    patient = await get_or_create_patient(session, body.patient)
    dept = await get_department(session, result.department)
    if dept is None:
        raise RuntimeError(f"department '{result.department}' is not seeded")

    visit = Visit(
        patient_id=patient.id,
        department_id=dept.id,
        chief_complaint=body.chief_complaint,
        checked_in_at=now,
    )
    session.add(visit)
    await session.flush()
    session.add(
        TriageAssessment(
            visit_id=visit.id,
            esi_level=result.esi_level,
            source=TriageSource.RULES,
            vitals=body.vitals.model_dump(mode="json", exclude_none=True),
            symptoms=list(body.symptoms),
            red_flags=list(result.red_flags),
            explanation=result.explanation,
            created_by=actor_id,
            created_at=now,
        )
    )
    session.add(
        AuditLog(
            actor_id=actor_id,
            action="visit.check_in",
            entity_type="visit",
            entity_id=str(visit.id),
            payload={"esi_level": result.esi_level, "department": dept.code,
                     "rules": [r.rule_id for r in result.reasons]},
        )
    )
    await session.commit()  # durable first: from here on the visit survives a Redis outage

    position = None
    try:
        await queues.add(dept.code, str(visit.id), result.esi_level, now.timestamp())
        position = await queues.position(dept.code, str(visit.id))
    except RedisError:
        log.warning("Redis unavailable at check-in; visit %s saved, reconcile will enqueue it", visit.id)
    await queues.notify(dept.code)

    return CheckInOut(
        visit_id=visit.id,
        esi_level=result.esi_level,
        department=dept.code,
        explanation=result.explanation,
        red_flags=list(result.red_flags),
        missing_info=list(result.missing_info),
        unrecognized_symptoms=list(result.unrecognized_symptoms),
        queue_position=position,
    )


async def call_next(session: AsyncSession, queues: QueueService, dept: Department, caller: User) -> Visit | None:
    """Atomically take the next patient. Returns None when the queue is empty.

    1. ZPOPMIN removes the head in one atomic Redis command: no two callers get the same visit.
    2. A conditional UPDATE (... WHERE status='waiting') is a second guard against stale entries.
    3. If the DB step fails, the entry goes back with its original score.
    """
    # copy plain values now: session.rollback() expires loaded ORM objects, and touching an
    # expired attribute in async code triggers a lazy load that fails (MissingGreenlet)
    dept_code, dept_id, caller_id = dept.code, dept.id, caller.id
    while True:
        popped = await queues.pop_next(dept_code)
        if popped is None:
            return None
        visit_id, score = popped
        try:
            res = await session.execute(
                update(Visit)
                .where(
                    Visit.id == uuid.UUID(visit_id),
                    Visit.status == VisitStatus.WAITING,
                    Visit.department_id == dept_id,  # not moved by an override
                )
                .values(status=VisitStatus.CALLED, called_at=datetime.now(timezone.utc), called_by=caller_id)
            )
            if res.rowcount == 0:  # stale entry (cancelled, already called): drop it, try the next
                await session.rollback()
                continue
            session.add(
                AuditLog(actor_id=caller_id, action="visit.called", entity_type="visit",
                         entity_id=visit_id, payload={"department": dept_code})
            )
            await session.commit()
        except Exception:
            await session.rollback()
            await queues.restore(dept_code, visit_id, score)
            raise
        await queues.notify(dept_code)
        return (
            await session.execute(
                select(Visit)
                .where(Visit.id == uuid.UUID(visit_id))
                .options(selectinload(Visit.assessments), selectinload(Visit.patient))
                .execution_options(populate_existing=True)
            )
        ).scalar_one()


async def reconcile(session: AsyncSession, queues: QueueService) -> dict[str, int]:
    """Make Redis match Postgres: re-add waiting visits that are missing, drop entries that
    should not be there. Idempotent, and safe to run while the system is live."""
    depts = (await session.execute(select(Department))).scalars().all()
    added = removed = 0
    for dept in depts:
        visits = (
            await session.execute(
                select(Visit)
                .where(Visit.status == VisitStatus.WAITING, Visit.department_id == dept.id)
                .options(selectinload(Visit.assessments))
            )
        ).scalars().all()
        expected = {
            str(v.id): score_for(current_level(v), epoch(v.checked_in_at)) for v in visits if v.assessments
        }
        actual = await queues.members(dept.code)
        changed = False
        for vid, score in expected.items():
            if vid not in actual:
                added += 1
                changed = True
            await queues.restore(dept.code, vid, score)  # idempotent; also repairs wrong scores
        for vid in actual - expected.keys():
            await queues.remove(dept.code, vid)
            removed += 1
            changed = True
        if changed:
            await queues.notify(dept.code)
    return {"added": added, "removed": removed}


async def queue_entries(session: AsyncSession, queues: QueueService, dept_code: str, limit: int = 100) -> list[QueueEntry]:
    """The live queue in service order, joined with patient and latest-assessment details."""
    ordered = await queues.list(dept_code, limit)
    ids = [uuid.UUID(v) for v, _ in ordered]
    visits = {
        v.id: v
        for v in (
            await session.execute(
                select(Visit)
                .where(Visit.id.in_(ids))
                .options(selectinload(Visit.assessments), selectinload(Visit.patient))
            )
        ).scalars()
    }
    out: list[QueueEntry] = []
    for vid in ids:
        v = visits.get(vid)
        if v is None or not v.assessments:
            continue
        latest = v.assessments[-1]
        out.append(
            QueueEntry(
                position=len(out) + 1, visit_id=v.id, uhid=v.patient.uhid, patient_name=v.patient.full_name,
                esi_level=latest.esi_level, chief_complaint=v.chief_complaint,
                waiting_minutes=minutes_since(v.checked_in_at),
                explanation=latest.explanation, source=latest.source.value,
            )
        )
    return out


async def override(session: AsyncSession, queues: QueueService, visit_id: uuid.UUID,
                   body: OverrideIn, actor: User) -> OverrideOut:
    """Staff change a waiting patient's priority. History is kept (a new assessment row), the
    reason is mandatory, the original arrival time is preserved, and it is audited.

    Safety rule: a nurse cannot lower a patient from ESI 1-2 to 3 or below; a doctor must."""
    visit = (
        await session.execute(
            select(Visit).where(Visit.id == visit_id).options(selectinload(Visit.assessments))
        )
    ).scalar_one_or_none()
    if visit is None:
        raise NotFoundError("Visit not found")
    if visit.status != VisitStatus.WAITING:
        raise ConflictError("Only waiting patients can be re-prioritised")

    old_level = current_level(visit)
    if body.esi_level == old_level:
        raise ConflictError(f"Visit is already at ESI {old_level}")
    if actor.role == Role.NURSE and old_level <= 2 and body.esi_level > 2:
        raise ForbiddenError("Lowering an ESI 1-2 patient below ESI 3 needs a doctor")

    old_dept = await session.get(Department, visit.department_id)
    new_dept = old_dept
    if body.esi_level <= 2 and old_dept.code != "emergency":
        new_dept = await get_department(session, "emergency")  # urgent patients belong in emergency

    # plain values: rollback/commit can expire ORM objects, and async code cannot lazy-load
    vid, old_code, new_code, new_dept_id = str(visit.id), old_dept.code, new_dept.code, new_dept.id
    checked_in = epoch(visit.checked_in_at)
    actor_id, actor_name = actor.id, actor.full_name

    # Conditional UPDATE: succeeds only if the patient is STILL waiting (and takes the row lock),
    # so an override cannot race with a nurse calling that patient.
    res = await session.execute(
        update(Visit).where(Visit.id == visit_id, Visit.status == VisitStatus.WAITING)
        .values(department_id=new_dept_id)
    )
    if res.rowcount == 0:
        await session.rollback()
        raise ConflictError("Patient was just called")
    session.add(
        TriageAssessment(
            visit_id=visit_id, esi_level=body.esi_level, source=TriageSource.STAFF_OVERRIDE,
            explanation=f"Override by {actor_name}: {body.reason} (was ESI {old_level})",
            created_by=actor_id, created_at=datetime.now(timezone.utc),
        )
    )
    session.add(
        AuditLog(
            actor_id=actor_id, action="visit.override", entity_type="visit", entity_id=vid,
            payload={"from_level": old_level, "to_level": body.esi_level, "reason": body.reason,
                     "from_department": old_code, "to_department": new_code},
        )
    )
    await session.commit()

    try:
        if new_code != old_code:
            await queues.remove(old_code, vid)
            await queues.add(new_code, vid, body.esi_level, checked_in)
        else:
            # XX: never re-adds a patient who was just called; arrival time is kept
            await queues.update_priority(old_code, vid, body.esi_level, checked_in)
    except RedisError:
        log.warning("Redis unavailable during override of %s; reconcile will repair the queue", vid)
    await queues.notify(old_code)
    if new_code != old_code:
        await queues.notify(new_code)

    return OverrideOut(visit_id=visit_id, old_level=old_level, new_level=body.esi_level, department=new_code)
