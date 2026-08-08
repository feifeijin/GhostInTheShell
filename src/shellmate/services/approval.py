"""The approval gate: ask before the one step that leaves the machine.

`WAITING_APPROVAL` has been in the Run FSM since v0.1 and was never used, because
until publishing existed there was nothing worth stopping for. Now there is.

**The gate is on publishing, and only on publishing.** Not on starting a run, not on
each file the agent writes, not on committing. Those are all reversible: they happen
inside a private worktree on a branch nobody else can see, and `git branch -D` undoes
every one of them. Pushing is the first act with a consequence outside this machine —
it appears in a colleague's notifications, it triggers someone's CI minutes, and it
cannot be taken back by deleting a local branch.

Gating anything earlier would produce the failure mode that kills approval systems:
so many prompts that the human stops reading them and approves reflexively. One
prompt per run, at the moment it matters, is a prompt that still gets read.

Denial is **not** a failure. The run completes, the branch stays, and the operator
has exactly what they had before — a reviewable branch — minus a push they did not
want. Recording it as FAILED would be a lie that pollutes every metric.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Project, Run, RunState, Task
from shellmate.core.ports import Notification, StateStore
from shellmate.services.bus import EventBus
from shellmate.services.display import ago, usage_short
from shellmate.services.notify import Notifier

log = logging.getLogger(__name__)

GRANTED = "granted"
DENIED = "denied"


@dataclass
class PendingApproval:
    run: Run
    task: Task | None
    project: Project | None

    @property
    def title(self) -> str:
        return self.task.title if self.task else self.run.id

    def summary(self) -> str:
        where = self.project.name if self.project else self.run.project_id
        return (f"{self.run.id}  {self.title[:44]:44} {where}  "
                f"{ago(self.run.updated_at)}")


class ApprovalService:
    """Requesting, granting and denying permission to publish."""

    def __init__(self, store: StateStore, bus: EventBus,
                 notifier: Notifier | None = None) -> None:
        self.store = store
        self.bus = bus
        self.notifier = notifier

    def required_for(self, project: Project | None) -> bool:
        return bool(project and project.require_approval)

    async def request(self, run: Run, task: Task, project: Project,
                      gate_summary: str = "") -> None:
        """Record that this run is waiting, and tell the human what they are
        deciding about. The state transition itself belongs to the supervisor."""
        run.approval = ""
        run.approval_note = ""
        await self.store.update_run(run)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.HUMAN_INTERVENTION_REQUIRED, run_id=run.id,
            task_id=task.id, project_id=project.id,
            data={"reason": "policy_block", "detail": "approval required to publish",
                  "branch": run.branch, "gates": gate_summary[:200]}))
        if self.notifier:
            await self.notifier.notify(Notification(
                kind="question", run_id=run.id, task_id=task.id,
                text=self._message(run, task, project, gate_summary)))

    def _message(self, run: Run, task: Task, project: Project,
                 gate_summary: str) -> str:
        return "\n".join([
            f"🔐 {task.title}",
            f"ready to push to {project.remote} — your call",
            f"branch {run.branch} · {usage_short(run.usage)}",
            gate_summary or "gates passed",
            "",
            f"approve: shellmate approve {run.id}",
            f"deny:    shellmate deny {run.id} --note \"...\"",
        ])

    async def decide(self, run: Run, granted: bool, note: str = "",
                     by: str = "") -> Run:
        """Record the decision. Idempotent — a second click changes nothing."""
        if run.state is not RunState.WAITING_APPROVAL:
            raise ValueError(
                f"{run.id} is {run.state.value}, not waiting for approval")
        if run.approval:
            return run
        run.approval = GRANTED if granted else DENIED
        run.approval_note = note[:1000]
        await self.store.update_run(run)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.HUMAN_INTERVENTION_RESOLVED, run_id=run.id,
            task_id=run.task_id, project_id=run.project_id,
            data={"approval": run.approval, "note": note[:200], "by": by}))
        log.info("approval %s for %s by %s", run.approval, run.id, by or "operator")
        return run

    async def pending(self, project_id: str | None = None) -> list[PendingApproval]:
        runs = await self.store.list_runs(states=[RunState.WAITING_APPROVAL])
        out = []
        for run in runs:
            if run.approval:
                continue      # decided, waiting only for the supervisor to notice
            if project_id and run.project_id != project_id:
                continue
            out.append(PendingApproval(
                run=run,
                task=await self.store.get_task(run.task_id),
                project=await self.store.get_project(run.project_id)))
        out.sort(key=lambda p: p.run.updated_at)
        return out

    async def find(self, ref: str) -> Run:
        runs = await self.store.list_runs(states=[RunState.WAITING_APPROVAL])
        matches = [r for r in runs if r.id == ref or r.id.endswith(ref)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ValueError(f"no run waiting for approval matches '{ref}'")
        raise ValueError(f"'{ref}' is ambiguous ({len(matches)} waiting)")
