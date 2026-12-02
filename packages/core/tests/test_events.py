import asyncio

from selfmcp_core.events import LocalEventBus


async def test_subscribe_then_publish():
    bus = LocalEventBus()
    sub = bus.subscribe("catalog_changed")
    await bus.publish("catalog_changed", 3)
    await bus.publish("prompts_changed", 9)
    assert await asyncio.wait_for(anext(sub), 1) == 3
    assert sub.queue.empty()
    await sub.aclose()
    await bus.publish("catalog_changed", 4)
    assert sub.queue.empty()


async def test_slow_consumer_keeps_newest():
    bus = LocalEventBus(maxsize=2)
    sub = bus.subscribe("catalog_changed")
    for v in range(1, 6):
        await bus.publish("catalog_changed", v)
    got = [sub.queue.get_nowait() for _ in range(sub.queue.qsize())]
    assert got[-1] == 5 and len(got) == 2
