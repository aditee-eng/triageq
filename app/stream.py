"""Server-Sent Events for the live dashboard, fed by Redis pub/sub.

Every change (check-in, call-next, override, reconcile) publishes a tiny "changed" message on
`events:<department>`. Each open dashboard connection is subscribed, and on each message (or every
`heartbeat` seconds, which also refreshes waiting times) it receives a full snapshot. Going through
Redis means it works with any number of API processes.
"""
import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable

from redis.asyncio import Redis

from app.queue import channel_for


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def queue_event_stream(
    redis: Redis,
    dept_code: str,
    build_snapshot: Callable[[], Awaitable[dict]],
    heartbeat: float = 15.0,
) -> AsyncIterator[str]:
    pubsub = redis.pubsub()
    # Subscribe BEFORE taking the first snapshot, so a change that lands in between is not missed.
    await pubsub.subscribe(channel_for(dept_code))
    try:
        yield sse("snapshot", await build_snapshot())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + heartbeat
        while True:
            msg = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=max(deadline - loop.time(), 0.0)
            )
            if msg is None:
                # get_message also returns None right away when it swallows the subscribe
                # confirmation, so only treat None as a heartbeat once the deadline has passed
                if loop.time() < deadline:
                    continue
            else:
                # collapse a burst of changes into a single snapshot
                while await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05) is not None:
                    pass
            deadline = loop.time() + heartbeat
            yield sse("snapshot", await build_snapshot())
    finally:
        await pubsub.unsubscribe()
        await pubsub.aclose()
