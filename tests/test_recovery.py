"""Redis loss under a running API, and two check-ins racing to create the same patient."""
import asyncio
from contextlib import suppress

from sqlalchemy import func, select

from app.main import reconcile_forever
from app.models import Patient, Visit
from tests.test_visits import body, check_in, nurse  # noqa: F401  (fixture)


async def test_queue_is_repaired_after_redis_is_wiped(client, nurse, redis, session_factory):  # noqa: F811
    visit = await check_in(client, nurse, ["fever"])
    await redis.flushall()

    task = asyncio.create_task(reconcile_forever(session_factory, redis, 0.01))
    try:
        for _ in range(200):
            if await redis.zcard("queue:general_medicine"):
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    r = await client.post("/queues/general_medicine/call-next", headers=nurse)
    assert r.status_code == 200 and r.json()["visit_id"] == visit["visit_id"]


async def test_simultaneous_check_ins_share_one_new_patient(client, nurse, session_factory):  # noqa: F811
    payload = body(["fever"])
    responses = await asyncio.gather(
        *[client.post("/visits/check-in", json=payload, headers=nurse) for _ in range(5)]
    )
    assert [r.status_code for r in responses] == [201] * 5

    async with session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(Patient)) == 1
        assert await s.scalar(select(func.count()).select_from(Visit)) == 5


async def test_entry_left_in_an_old_department_is_not_served(client, nurse, redis):  # noqa: F811
    visit = await check_in(client, nurse, ["fever"])
    await redis.zadd("queue:surgery", {visit["visit_id"]: 0})

    r = await client.post("/queues/surgery/call-next", headers=nurse)
    assert r.status_code == 204
