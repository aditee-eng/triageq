import asyncio
import itertools
import json
import uuid

import pytest
from sqlalchemy import select

from app import visit_service
from app.models import AuditLog, Role, TriageAssessment, Visit, VisitStatus
from app.queue import QueueService
from app.stream import queue_event_stream
from tests.conftest import make_user

_n = itertools.count(1000)


def body(symptoms):
    n = next(_n)
    return {
        "patient": {"uhid": f"UH{n}", "full_name": f"Patient {n}", "date_of_birth": "1990-05-01", "sex": "male"},
        "chief_complaint": "complaint",
        "symptoms": symptoms,
    }


@pytest.fixture()
async def nurse(client, session_factory, auth_header):
    await make_user(session_factory, "nurse@h.in", Role.NURSE)
    return await auth_header(client, "nurse@h.in")


@pytest.fixture()
async def doctor(client, session_factory, auth_header):
    await make_user(session_factory, "doc@h.in", Role.DOCTOR)
    return await auth_header(client, "doc@h.in")


@pytest.fixture()
async def admin(client, session_factory, auth_header):
    await make_user(session_factory, "admin@h.in", Role.ADMIN)
    return await auth_header(client, "admin@h.in")


async def check_in(client, h, symptoms):
    r = await client.post("/visits/check-in", json=body(symptoms), headers=h)
    assert r.status_code == 201, r.text
    return r.json()


async def override(client, h, visit_id, level, reason="clinical judgement"):
    return await client.post(f"/visits/{visit_id}/override", json={"esi_level": level, "reason": reason}, headers=h)


# ---------- override ----------
async def test_escalating_to_esi2_moves_patient_to_emergency_and_first_in_line(client, nurse):
    waiting = await check_in(client, nurse, ["cough"])  # ESI 4, general_medicine
    assert waiting["department"] == "general_medicine" and waiting["esi_level"] == 4
    chest = await check_in(client, nurse, ["chest_pain"])  # ESI 2, emergency
    r = await override(client, nurse, waiting["visit_id"], 2, "looks grey and sweaty")
    assert r.status_code == 200
    assert r.json() == {"visit_id": waiting["visit_id"], "old_level": 4, "new_level": 2, "department": "emergency"}
    assert (await client.get("/queues/general_medicine", headers=nurse)).json() == []
    emergency = (await client.get("/queues/emergency", headers=nurse)).json()
    # both are ESI 2 now; the escalated patient arrived FIRST and keeps that arrival time, so goes first
    assert [e["visit_id"] for e in emergency] == [waiting["visit_id"], chest["visit_id"]]
    assert emergency[0]["source"] == "staff_override" and "grey and sweaty" in emergency[0]["explanation"]


async def test_override_keeps_original_arrival_time(client, nurse):
    a = await check_in(client, nurse, ["fever"])  # ESI 3, general_medicine, arrives first
    b = await check_in(client, nurse, ["fever"])
    assert (await override(client, nurse, a["visit_id"], 4)).status_code == 200  # A drops behind B
    ids = [e["visit_id"] for e in (await client.get("/queues/general_medicine", headers=nurse)).json()]
    assert ids == [b["visit_id"], a["visit_id"]]
    assert (await override(client, nurse, a["visit_id"], 3)).status_code == 200  # back to 3: first again
    ids = [e["visit_id"] for e in (await client.get("/queues/general_medicine", headers=nurse)).json()]
    assert ids == [a["visit_id"], b["visit_id"]]


async def test_override_is_recorded_in_history_and_audit(client, nurse, doctor, admin, session_factory):
    v = await check_in(client, nurse, ["fever"])
    await override(client, doctor, v["visit_id"], 2, "suspected sepsis")
    history = (await client.get(f"/visits/{v['visit_id']}/history", headers=nurse)).json()
    assert [h["esi_level"] for h in history] == [3, 2]
    assert [h["source"] for h in history] == ["rules", "staff_override"]
    audit = (await client.get("/audit", params={"entity_id": v["visit_id"]}, headers=admin)).json()
    assert [a["action"] for a in audit] == ["visit.override", "visit.check_in"]  # newest first
    assert audit[0]["payload"]["reason"] == "suspected sepsis"
    assert audit[0]["payload"]["from_level"] == 3 and audit[0]["payload"]["to_level"] == 2


async def test_reason_is_required(client, nurse):
    v = await check_in(client, nurse, ["fever"])
    r = await client.post(f"/visits/{v['visit_id']}/override", json={"esi_level": 2}, headers=nurse)
    assert r.status_code == 422
    assert (await override(client, nurse, v["visit_id"], 2, "x")).status_code == 422  # too short


@pytest.mark.parametrize("level", [0, 6])
async def test_invalid_level_rejected(client, nurse, level):
    v = await check_in(client, nurse, ["fever"])
    assert (await override(client, nurse, v["visit_id"], level)).status_code == 422


async def test_override_to_same_level_is_a_conflict(client, nurse):
    v = await check_in(client, nurse, ["fever"])
    assert (await override(client, nurse, v["visit_id"], 3)).status_code == 409


async def test_cannot_override_a_called_patient(client, nurse):
    v = await check_in(client, nurse, ["chest_pain"])
    await client.post("/queues/emergency/call-next", headers=nurse)
    assert (await override(client, nurse, v["visit_id"], 1)).status_code == 409


async def test_unknown_visit_404(client, nurse):
    assert (await override(client, nurse, str(uuid.uuid4()), 2)).status_code == 404


async def test_nurse_cannot_downgrade_esi1_or_2_but_doctor_can(client, nurse, doctor):
    v = await check_in(client, nurse, ["chest_pain"])  # ESI 2
    r = await override(client, nurse, v["visit_id"], 4)
    assert r.status_code == 403 and "doctor" in r.json()["detail"]
    assert (await override(client, nurse, v["visit_id"], 1)).status_code == 200  # escalating is fine
    assert (await override(client, doctor, v["visit_id"], 4, "false alarm, ECG normal")).status_code == 200


async def test_nurse_can_downgrade_a_non_critical_patient(client, nurse):
    v = await check_in(client, nurse, ["abdominal_pain"])  # ESI 3
    assert (await override(client, nurse, v["visit_id"], 5)).status_code == 200


async def test_admin_and_patient_cannot_override(client, admin, nurse, session_factory, auth_header):
    v = await check_in(client, nurse, ["fever"])
    assert (await override(client, admin, v["visit_id"], 2)).status_code == 403
    await make_user(session_factory, "p@h.in", Role.PATIENT)
    ph = await auth_header(client, "p@h.in")
    assert (await override(client, ph, v["visit_id"], 2)).status_code == 403


async def test_override_after_redis_wipe_does_not_resurrect_and_reconcile_uses_override(
    client, nurse, admin, redis
):
    v = await check_in(client, nurse, ["fever"])
    await redis.flushall()
    assert (await override(client, nurse, v["visit_id"], 4)).status_code == 200
    assert (await client.get("/queues/general_medicine", headers=nurse)).json() == []  # XX: not re-added
    await client.post("/queues/admin/reconcile", headers=admin)
    q = (await client.get("/queues/general_medicine", headers=nurse)).json()
    assert [(e["visit_id"], e["esi_level"]) for e in q] == [(v["visit_id"], 4)]


async def test_override_racing_call_next_never_corrupts_state(client, nurse, doctor, session_factory):
    for _ in range(10):
        v = await check_in(client, nurse, ["fever"])
    await asyncio.gather(
        *[override(client, nurse, v["visit_id"], 4) for _ in range(3)],
        *[client.post("/queues/general_medicine/call-next", headers=doctor) for _ in range(10)],
    )
    async with session_factory() as s:
        visits = (await s.execute(select(Visit))).scalars().all()
    assert all(x.status == VisitStatus.CALLED for x in visits)  # everyone was called exactly once
    assert (await client.get("/queues/general_medicine", headers=nurse)).json() == []


# ---------- audit endpoint ----------
async def test_audit_is_admin_only_and_filterable(client, nurse, admin):
    await check_in(client, nurse, ["fever"])
    assert (await client.get("/audit", headers=nurse)).status_code == 403
    assert (await client.get("/audit")).status_code == 401
    rows = (await client.get("/audit", params={"action": "visit.check_in"}, headers=admin)).json()
    assert len(rows) == 1 and rows[0]["entity_type"] == "visit"
    assert (await client.get("/audit", params={"limit": 0}, headers=admin)).status_code == 422


async def test_audit_has_no_write_endpoints(client, admin):
    for method in ("post", "put", "patch", "delete"):
        r = await getattr(client, method)("/audit", headers=admin)
        assert r.status_code == 405


# ---------- queue listing ----------
async def test_queue_summary_lists_departments_with_lengths(client, nurse):
    await check_in(client, nurse, ["chest_pain"])
    summary = {q["code"]: q["length"] for q in (await client.get("/queues", headers=nurse)).json()}
    assert summary["emergency"] == 1 and summary["general_medicine"] == 0 and "ent" in summary


# ---------- live stream ----------
async def snapshot_builder(session_factory, redis, code):
    async def build():
        async with session_factory() as s:
            qs = QueueService(redis)
            entries = await visit_service.queue_entries(s, qs, code, 200)
            return {"department": code, "length": await qs.length(code),
                    "entries": [e.model_dump(mode="json") for e in entries]}
    return build


def parse(chunk: str) -> dict:
    assert chunk.startswith("event: snapshot\ndata: ") and chunk.endswith("\n\n")
    return json.loads(chunk.split("data: ", 1)[1])


async def test_stream_sends_snapshot_then_pushes_a_new_one_on_every_change(
    client, nurse, session_factory, redis
):
    build = await snapshot_builder(session_factory, redis, "emergency")
    stream = queue_event_stream(redis, "emergency", build, heartbeat=30)
    first = parse(await asyncio.wait_for(anext(stream), 5))
    assert first["length"] == 0 and first["entries"] == []

    await check_in(client, nurse, ["chest_pain"])
    second = parse(await asyncio.wait_for(anext(stream), 5))
    assert second["length"] == 1 and second["entries"][0]["esi_level"] == 2

    await client.post("/queues/emergency/call-next", headers=nurse)
    third = parse(await asyncio.wait_for(anext(stream), 5))
    assert third["length"] == 0
    await stream.aclose()


async def test_stream_only_receives_its_own_departments_changes(client, nurse, session_factory, redis):
    build = await snapshot_builder(session_factory, redis, "emergency")
    stream = queue_event_stream(redis, "emergency", build, heartbeat=0.3)
    await asyncio.wait_for(anext(stream), 5)
    await check_in(client, nurse, ["sore_throat"])  # ent, not emergency
    # next event is only the heartbeat refresh (0.3s), still showing an empty emergency queue
    snap = parse(await asyncio.wait_for(anext(stream), 5))
    assert snap["entries"] == []
    await stream.aclose()


async def test_stream_heartbeat_refreshes_even_without_changes(session_factory, redis):
    build = await snapshot_builder(session_factory, redis, "emergency")
    stream = queue_event_stream(redis, "emergency", build, heartbeat=0.2)
    await asyncio.wait_for(anext(stream), 5)
    await asyncio.wait_for(anext(stream), 5)  # arrives by itself
    await stream.aclose()


async def test_stream_unsubscribes_when_closed(session_factory, redis):
    build = await snapshot_builder(session_factory, redis, "emergency")
    stream = queue_event_stream(redis, "emergency", build, heartbeat=30)
    await asyncio.wait_for(anext(stream), 5)
    assert dict(await redis.pubsub_numsub("events:emergency"))["events:emergency"] == 1
    await stream.aclose()
    assert dict(await redis.pubsub_numsub("events:emergency"))["events:emergency"] == 0


async def test_stream_endpoint_requires_login_and_known_department(client, nurse):
    assert (await client.get("/queues/emergency/stream")).status_code == 401
    assert (await client.get("/queues/nope/stream", headers=nurse)).status_code == 404


async def test_a_failing_publish_never_breaks_check_in(client, nurse, monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    async def boom(self, *a, **k):
        raise RedisConnectionError("down")

    monkeypatch.setattr("fakeredis.aioredis.FakeRedis.publish", boom)
    r = await client.post("/visits/check-in", json=body(["chest_pain"]), headers=nurse)
    assert r.status_code == 201 and r.json()["queue_position"] == 1


async def test_dashboard_page_is_served(client):
    r = await client.get("/dashboard")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]


async def test_stream_sends_nothing_extra_while_idle(session_factory, redis):
    """Regression: on real Redis, swallowing the subscribe confirmation made get_message() return
    None instantly, which the loop mistook for a heartbeat and sent a duplicate snapshot."""
    build = await snapshot_builder(session_factory, redis, "emergency")
    stream = queue_event_stream(redis, "emergency", build, heartbeat=30)
    await asyncio.wait_for(anext(stream), 5)  # initial snapshot
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(anext(stream), 0.7)  # nothing changed and heartbeat is 30s: must stay quiet
    await stream.aclose()
