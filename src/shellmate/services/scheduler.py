"""Scheduler: dispatch decisions + adoption on restart.

Concurrency counts *actively working* runs (PREPARING/RUNNING/RESUMING/FINALIZING),
not runs parked in wait states — a run waiting five hours for quota must not hold
a work slot. Supervisors park themselves; the scheduler only starts them.
"""

from __future__ import annotations

import asyncio
import logging

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Run, RunState, TaskState
from shellmate.core.policy import default_budget
from shellmate.services.supervisor import Deps, RunSupervisor

log = logging.getLogger(__name__)

WORKING_STATES = [RunState.QUEUED, RunState.PREPARING, RunState.RUNNING,
                  RunState.RESUMING, RunState.FINALIZING, RunState.PUBLISHING,
                  RunState.ADOPTING]


class Scheduler:
    def __init__(self, deps: Deps, max_concurrent: int = 2, tick_s: float = 1.0) -> None:
        self.d = deps
        self.max_concurrent = max_concurrent
        self.tick_s = tick_s
        self._supervisors: dict[str, asyncio.Task] = {}
        self._loop_task: asyncio.Task | None = None
        self._stopping = False

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        await self.adopt_all()
        self._loop_task = asyncio.create_task(self._loop(), name="scheduler")

    async def stop(self) -> None:
        self._stopping = True
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
        for run_id, sup in list(self._supervisors.items()):
            sup.cancel()
            try:
                await sup
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                log.exception("supervisor for %s errored during shutdown", run_id)
        self._supervisors.clear()

    async def wait_idle(self) -> None:
        """Test/utility helper: wait until every spawned supervisor finished."""
        while self._supervisors:
            await asyncio.gather(*list(self._supervisors.values()), return_exceptions=True)
            self._reap()

    # -- internals ---------------------------------------------------------
    def _reap(self) -> None:
        for run_id, task in list(self._supervisors.items()):
            if task.done():
                del self._supervisors[run_id]

    def _spawn(self, run_id: str, adopted_from: RunState | None = None) -> None:
        sup = RunSupervisor(run_id, self.d, adopted_from=adopted_from)
        self._supervisors[run_id] = asyncio.create_task(
            sup.run_loop(), name=f"supervisor:{run_id}")

    async def _working_count(self) -> int:
        runs = await self.d.store.list_runs(states=WORKING_STATES)
        return len([r for r in runs if r.id in self._supervisors])

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await self.dispatch_once()
            except Exception:  # noqa: BLE001 - the dispatch loop must survive anything
                log.exception("dispatch tick failed")
            await asyncio.sleep(self.tick_s)

    async def dispatch_once(self) -> int:
        """Dispatch as many pending tasks as capacity allows. Returns dispatch count."""
        self._reap()
        dispatched = 0
        while (await self._working_count()) < self.max_concurrent:
            task = await self.d.store.next_pending_task()
            if task is None:
                break
            project = await self.d.store.get_project(task.project_id)
            if project is None:
                task.state = TaskState.FAILED
                await self.d.store.update_task(task)
                log.error("task %s references missing project %s", task.id, task.project_id)
                continue
            agent = task.agent or project.default_agent
            run = Run(task_id=task.id, project_id=project.id, agent=agent,
                      budget=default_budget())
            task.state = TaskState.RUNNING
            await self.d.store.update_task(task)
            await self.d.store.add_run(run)
            await self.d.bus.publish(PlatformEvent(
                kind=EventKind.RUN_CREATED, run_id=run.id, task_id=task.id,
                project_id=project.id, data={"agent": agent, "title": task.title}))
            self._spawn(run.id)
            dispatched += 1
        return dispatched

    async def adopt_all(self) -> int:
        """Rebuild supervisors for every in-flight run found in the store."""
        adopted = 0
        for run in await self.d.store.list_runs(states=list(fsm.ADOPTABLE_STATES)):
            prior = run.state
            if prior is not RunState.ADOPTING:
                run.state = fsm.transition(run.state, RunState.ADOPTING)
                await self.d.store.update_run(run)
            await self.d.bus.publish(PlatformEvent(
                kind=EventKind.RUN_STATE, run_id=run.id, task_id=run.task_id,
                project_id=run.project_id,
                data={"from": prior.value, "to": RunState.ADOPTING.value,
                      "note": "daemon restart adoption"}))
            self._spawn(run.id, adopted_from=prior)
            adopted += 1
        if adopted:
            log.info("adopted %d in-flight runs", adopted)
        return adopted
