"""Quota Tracker: learns limit behavior; the Scheduler decides with it."""

from __future__ import annotations

import logging
from datetime import datetime

from shellmate.core.events import AgentEvent, EventKind, PlatformEvent, utcnow
from shellmate.core.models import QuotaObservation, Run
from shellmate.core.policy import RESUME_JITTER_RANGE_S, compute_resume_at
from shellmate.core.ports import StateStore
from shellmate.services.bus import EventBus

log = logging.getLogger(__name__)


class QuotaTracker:
    def __init__(self, store: StateStore, bus: EventBus,
                 jitter_range_s: tuple[float, float] = RESUME_JITTER_RANGE_S) -> None:
        self.store = store
        self.bus = bus
        self.jitter_range_s = jitter_range_s

    async def observe_limit(self, ev: AgentEvent, run: Run) -> datetime:
        """Record a limit.reached observation; return when to attempt resume."""
        provider = str(ev.data.get("provider") or "unknown")
        reset_at = ev.reset_at()
        obs = QuotaObservation(provider=provider, reset_at=reset_at,
                               window=str(ev.data.get("window") or "unknown"),
                               note=f"run={run.id} msg={str(ev.data.get('message'))[:120]}")
        await self.store.add_quota_observation(obs)
        resume_at = compute_resume_at(utcnow(), provider, reset_at=reset_at,
                                      jitter_range_s=self.jitter_range_s)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.QUOTA_OBSERVED, run_id=run.id, task_id=run.task_id,
            project_id=run.project_id,
            data={"provider": provider, "window": obs.window,
                  "reset_at": reset_at.isoformat() if reset_at else None,
                  "resume_at": resume_at.isoformat()}))
        log.info("quota limit observed provider=%s run=%s resume_at=%s",
                 provider, run.id, resume_at.isoformat())
        return resume_at
