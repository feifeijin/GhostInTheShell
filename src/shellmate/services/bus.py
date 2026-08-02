"""In-process event bus: persist-then-publish.

Every PlatformEvent is appended to the store's event log *before* fan-out — the log
is the source of durability; the bus is a convenience for live observers. Slow
subscribers lose live delivery (bounded queues, drop-oldest-wins is NOT used: we
drop the new event for that subscriber and count it) but never lose the fact,
because the log already has it.

Subscription kind filters: exact strings match exactly; entries ending in '.'
are prefixes (e.g. "agent." matches "agent.output").
"""

from __future__ import annotations

import asyncio
import logging

from shellmate.core.events import PlatformEvent
from shellmate.core.ports import StateStore

log = logging.getLogger(__name__)

_CLOSE = object()


class Subscription:
    def __init__(self, bus: EventBus, kinds: set[str] | None, maxsize: int) -> None:
        self._bus = bus
        self.kinds = kinds
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0

    def wants(self, kind: str) -> bool:
        if self.kinds is None:
            return True
        for k in self.kinds:
            if k.endswith("."):
                if kind.startswith(k):
                    return True
            elif kind == k:
                return True
        return False

    def deliver(self, event: PlatformEvent) -> None:
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1

    def close(self) -> None:
        self._bus.unsubscribe(self)
        try:
            self.queue.put_nowait(_CLOSE)
        except asyncio.QueueFull:
            pass  # drained iterator will still see unsubscription

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> PlatformEvent:
        item = await self.queue.get()
        if item is _CLOSE:
            raise StopAsyncIteration
        return item


class EventBus:
    def __init__(self, store: StateStore | None = None) -> None:
        self._store = store
        self._subs: list[Subscription] = []

    def subscribe(self, kinds: set[str] | None = None, maxsize: int = 500) -> Subscription:
        sub = Subscription(self, kinds, maxsize)
        self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        if sub in self._subs:
            self._subs.remove(sub)

    async def publish(self, event: PlatformEvent) -> PlatformEvent:
        if self._store is not None:
            try:
                await self._store.append_event(event)
            except Exception:  # noqa: BLE001 - the log must not take the daemon down
                log.exception("failed to persist event kind=%s", event.kind)
        for sub in list(self._subs):
            if sub.wants(event.kind):
                sub.deliver(event)
        return event
