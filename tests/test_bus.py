from __future__ import annotations

import asyncio

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.services.bus import EventBus


@pytest.fixture
async def store(tmp_path):
    s = SqliteStore(str(tmp_path / "bus.db"))
    await s.connect()
    await s.migrate()
    yield s
    await s.close()


async def test_fan_out_to_multiple_subscribers(store):
    bus = EventBus(store)
    a, b = bus.subscribe(), bus.subscribe()
    await bus.publish(PlatformEvent(kind=EventKind.RUN_STATE, run_id="r1"))
    ev_a = await asyncio.wait_for(a.__anext__(), 1)
    ev_b = await asyncio.wait_for(b.__anext__(), 1)
    assert ev_a.run_id == ev_b.run_id == "r1"


async def test_persist_before_publish_assigns_id(store):
    bus = EventBus(store)
    sub = bus.subscribe()
    await bus.publish(PlatformEvent(kind=EventKind.TASK_CREATED))
    ev = await asyncio.wait_for(sub.__anext__(), 1)
    assert isinstance(ev.id, int)  # store id visible to live subscribers
    assert len(await store.tail_events(5)) == 1


async def test_kind_filters_exact_and_prefix(store):
    bus = EventBus(store)
    only_state = bus.subscribe(kinds={EventKind.RUN_STATE})
    agents = bus.subscribe(kinds={"agent."})
    await bus.publish(PlatformEvent(kind="agent.output", run_id="r"))
    await bus.publish(PlatformEvent(kind=EventKind.RUN_STATE, run_id="r"))
    ev = await asyncio.wait_for(agents.__anext__(), 1)
    assert ev.kind == "agent.output"
    ev2 = await asyncio.wait_for(only_state.__anext__(), 1)
    assert ev2.kind == EventKind.RUN_STATE
    assert only_state.queue.empty() and agents.queue.empty()


async def test_slow_subscriber_drops_but_log_keeps_the_fact(store):
    bus = EventBus(store)
    slow = bus.subscribe(maxsize=1)
    healthy = bus.subscribe()
    for i in range(3):
        await bus.publish(PlatformEvent(kind=EventKind.RUN_STATE, data={"i": i}))
    assert slow.dropped == 2
    assert healthy.queue.qsize() == 3
    assert len(await store.tail_events(10)) == 3  # durability unharmed


async def test_close_ends_iteration_and_unsubscribes(store):
    bus = EventBus(store)
    sub = bus.subscribe()
    sub.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(sub.__anext__(), 1)
    await bus.publish(PlatformEvent(kind=EventKind.RUN_STATE))  # no error, no delivery
    assert sub.queue.empty()


async def test_bus_survives_store_failure(store):
    bus = EventBus(store)
    sub = bus.subscribe()
    await store.close()  # simulate store outage
    await bus.publish(PlatformEvent(kind=EventKind.RUN_STATE, run_id="r9"))
    ev = await asyncio.wait_for(sub.__anext__(), 1)
    assert ev.run_id == "r9"  # live delivery still works; error was logged
    s2 = SqliteStore(str(store.db_path))
    await s2.connect()
    await s2.migrate()
    bus2 = EventBus(s2)
    await bus2.publish(PlatformEvent(kind=EventKind.RUN_STATE))
    await s2.close()
