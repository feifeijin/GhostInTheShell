"""SprintOrchestrator: a reconciliation loop one layer above the Supervisor.

The Supervisor reconciles a Run against the agent. This reconciles a *sprint* against
the tracker. It never talks to an agent, never parses agent output, and holds no
Scrum state of its own: every tick it re-reads the sprint from the `ScrumProvider`
and asks "given what the tracker says now, and what my executions say, what should
change?"

Why a loop rather than a workflow engine: the same reason Kubernetes reconciles
instead of scripting. A sprint is interrupted constantly — quota walls, restarts, a
human reprioritising at 11pm, a task deleted mid-flight. A loop that recomputes from
observed state handles all of those with one mechanism; a scripted pipeline needs a
special case for each and still breaks on the one nobody thought of.

**On the local `tasks` table (ADR-0014).** A Run needs a row in ShellMate's v0.1
`tasks` table. Under Scrum orchestration those rows are *work orders* — "run the
developer agent on subtask 3", "run the reviewer" — derived from provider data each
time and thrown away. They are not a backlog, are never shown as one, and are never
edited by a human. One external Task produces many work orders. ADR-0011 is intact:
no Scrum concept is stored, only the execution of one.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent, utcnow
from shellmate.core.models import (
    AgentRole,
    Budget,
    EscalationReason,
    OperatingMode,
    Project,
    Run,
    SprintBudget,
    SprintExecution,
    SprintExecutionState,
    Task,
    TaskExecution,
    TaskExecutionState,
    TaskState,
)
from shellmate.core.policy import default_budget
from shellmate.core.ports import Notification, PublishError, StateStore
from shellmate.core.scrum import ScrumProvider, ScrumProviderError, SprintRef, TaskRef
from shellmate.services import sprint_report
from shellmate.services import subtasks as subtask_svc
from shellmate.services.bus import EventBus
from shellmate.services.escalation import EscalationService
from shellmate.services.notify import Notifier
from shellmate.services.publish import Publisher
from shellmate.services.roles import developer_instructions
from shellmate.services.sprint_plan import (
    DispatchPlan,
    Drift,
    ReconcilePlan,
    reconcile,
    select_ready,
    sprint_is_finished,
    sprint_progress,
)
from shellmate.services.task_coordinator import TaskCoordinator
from shellmate.services.task_workspace import TaskWorkspace

if TYPE_CHECKING:  # pragma: no cover
    from shellmate.services.config import BudgetConfig

log = logging.getLogger(__name__)

T = TaskExecutionState
X = SprintExecutionState

#: How many times to retry a push before handing it to a human. A rejected push is
#: usually rejected for a reason that waiting does not change — a non-fast-forward
#: stays a non-fast-forward — and the unbounded version of this retried every six
#: seconds indefinitely, which is a busy loop wearing a retry's clothes.
MAX_PUBLISH_ATTEMPTS = 3


class SprintOrchestrator:
    def __init__(self, store: StateStore, bus: EventBus, provider: ScrumProvider,
                 workspaces: TaskWorkspace, notifier: Notifier | None = None,
                 report_status: bool = False,
                 coordinator: TaskCoordinator | None = None,
                 publisher: Publisher | None = None,
                 artifacts_dir: str | None = None,
                 budget: BudgetConfig | None = None,
                 max_concurrent_tasks: int | None = None,
                 mode: OperatingMode | None = None) -> None:
        self.budget = budget
        #: Applied to the SprintExecution on every tick, not only at creation.
        #: Concurrency is an operational knob — dropping it to 1 mid-sprint because
        #: the last one burned a quota window has to actually take effect, and a
        #: value frozen at discovery would leave you editing a file that does
        #: nothing. (Budgets are the opposite: fixed at discovery, so raising a
        #: default cannot silently widen a ceiling work is already running against.)
        self.max_concurrent_tasks = max_concurrent_tasks
        self.mode = mode
        self.store = store
        self.bus = bus
        self.provider = provider
        self.workspaces = workspaces
        self.notifier = notifier
        self.coordinator = coordinator
        self.publisher = publisher
        self.artifacts_dir = artifacts_dir
        self.escalations = EscalationService(store, bus, notifier)
        if coordinator is not None:
            # Share one boundary object so an escalation raised deep in the task
            # lifecycle reaches the same channels as one raised by drift detection.
            coordinator.escalations = self.escalations
        # Write-back is opt-in and narrow: execution facts only, never scope.
        self.report_status = report_status
        self._loop_task: asyncio.Task | None = None
        self._stopping = False

    # -- lifecycle ---------------------------------------------------------
    async def start(self, project: Project, tick_s: float = 5.0) -> None:
        await self.adopt(project)
        self._loop_task = asyncio.create_task(self._loop(project, tick_s),
                                              name="orchestrator")

    async def stop(self) -> None:
        self._stopping = True
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass

    async def _loop(self, project: Project, tick_s: float) -> None:
        while not self._stopping:
            try:
                await self.tick(project)
            except ScrumProviderError as exc:
                # The tracker being briefly unreachable must not fail a sprint. We
                # simply learn nothing this tick and try again.
                log.warning("scrum provider unavailable: %s", exc)
                if exc.fatal:
                    await self._pause_sprint(project, str(exc))
                    return
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("orchestrator tick failed")
            await asyncio.sleep(tick_s)

    # -- the tick ----------------------------------------------------------
    async def tick(self, project: Project) -> DispatchPlan:
        """One full reconciliation. Idempotent: running it twice changes nothing."""
        sprint = await self.provider.get_active_sprint(project.path)
        if sprint is None:
            return DispatchPlan(paused_reason="no active sprint")

        sx = await self._ensure_sprint_execution(project, sprint)
        if sx.state is X.PAUSED:
            return DispatchPlan(paused_reason="sprint paused")
        if sx.state is X.IDLE:
            await self._to_sprint(sx, X.ACTIVE, "first tick")

        tasks = await self.provider.list_tasks(sprint)
        executions = await self.store.list_task_executions(sx.id)

        plan = reconcile(tasks, executions)
        if plan.changed:
            executions = await self._apply(sx, project, plan, executions)

        by_id = {t.id: t for t in tasks}
        dispatch = select_ready(
            executions, by_id,
            max_concurrent=sx.max_concurrent_tasks,
            budget=sx.budget, usage=sx.usage,
            quota_blocked_until=await self._quota_block(project))

        if dispatch.paused:
            await self._note_pause(sx, dispatch.paused_reason)
        else:
            for tx in dispatch.ready:
                await self._start_task(sx, project, tx, by_id[tx.external_task_id],
                                       sprint)

        # Advance everything already in flight. This runs even when dispatch is
        # paused: a budget ceiling should stop us *starting* work, not stop us
        # finishing and merging what we already paid for.
        await self._advance_all(sx, project, executions, by_id, sprint)

        executions = await self.store.list_task_executions(sx.id)
        if sprint_is_finished(executions) and sx.state is X.ACTIVE:
            await self._to_sprint(sx, X.REPORTING, "all tasks terminal or waiting")
            await self._report_sprint(sx)
        return dispatch

    async def _report_sprint(self, sx: SprintExecution) -> None:
        """Write the Demo Brief and Retro Draft once the sprint stops moving.

        Written even when tasks are still parked on a human: "here is what got done
        and here is what is waiting on you" is more useful the day before the demo
        than a report that only appears once everything is perfect.
        """
        if not self.artifacts_dir:
            return
        try:
            paths = await sprint_report.write(self.store, sx, self.artifacts_dir)
        except OSError as exc:
            log.warning("could not write sprint artifacts: %s", exc)
            return
        await self.bus.publish(PlatformEvent(
            kind=EventKind.SPRINT_PROGRESS, project_id=sx.project_id,
            data={"sprint_execution_id": sx.id, "artifacts": paths}))
        if self.notifier:
            await self.notifier.notify(Notification(
                kind="done",
                text=f"Sprint {sx.sprint_name} wrapped up. Demo brief and retro "
                     f"draft:\n" + "\n".join(paths)))

    # -- advancing in-flight work -------------------------------------------
    async def _advance_all(self, sx: SprintExecution, project: Project,
                           executions: list[TaskExecution],
                           by_id: dict[str, TaskRef], sprint: SprintRef) -> None:
        if self.coordinator is None:
            return
        for tx in executions:
            task = by_id.get(tx.external_task_id)
            if task is None or tx.state in fsm.TASK_TERMINAL_STATES:
                continue
            subtasks = await self.provider.list_subtasks(task)
            step = await self.coordinator.advance(project, sx, tx, task, sprint,
                                                  subtasks)
            if step.action == "run" and step.role is not None:
                await self._spawn_run(project, tx, task, step.role,
                                      title=task.title, prompt=step.prompt)
            elif step.action == "publish":
                await self._publish(project, tx, task)

    async def _publish(self, project: Project, tx: TaskExecution,
                       task: TaskRef) -> None:
        """Push the Task's branch and open (or update) its one pull request.

        Publishing is per *Task*, not per Run — several Runs share the branch, so a
        re-push after rework updates the same PR rather than opening a second one.
        """
        if self.publisher is None or not self.publisher.enabled_for(project):
            # Without a remote there is nothing to review upstream; the local review
            # already passed, so the Task is as done as this project allows.
            await self._to_task(project, tx, T.IN_PR_REVIEW,
                                "publishing disabled for this project")
            await self._to_task(project, tx, T.AWAITING_MERGE,
                                "no remote configured; merge locally when ready")
            # Same fact as the PR path: a human must merge. Recording it only when a
            # remote happens to exist would make the intervention rate depend on
            # whether the project publishes, which is not what the number means.
            await self.escalations.note_needed(
                tx, EscalationReason.MERGE_AUTHORITY,
                f"branch {tx.branch} is ready; merge it when you are happy with it")
            return
        # The approval gate. This lived only in the Supervisor, which publishes
        # standalone v0.1 runs — so a project registered with --require-approval
        # pushed anyway whenever its work came through a sprint. Pushing is the
        # first irreversible act in the pipeline; gating it on one of the two paths
        # that perform it is the same as not gating it.
        if project.require_approval and not tx.publish_approved:
            await self._escalate(
                project, tx, EscalationReason.POLICY_BLOCK,
                f"ready to push {tx.branch} and open a pull request, and this "
                f"project asks first.\n"
                f"  approve: shellmate needs-me resolve {tx.id} --note approved\n"
                f"  decline: shellmate needs-me cancel {tx.id}  "
                f"(the branch and its commits are kept)")
            return

        if tx.publish_attempts >= MAX_PUBLISH_ATTEMPTS:
            await self._escalate(
                project, tx, EscalationReason.UNRECOVERABLE_ERROR,
                f"pushing {tx.branch} failed {tx.publish_attempts} times; retrying "
                f"further would only repeat it. Push by hand to see the error in "
                f"full: git -C {project.path} push origin {tx.branch}")
            return

        runs = await self.store.list_runs(task_execution_id=tx.id)
        if not runs:
            return
        order = await self.store.get_task(runs[-1].task_id)
        try:
            result = await self.publisher.publish(
                runs[-1], order, project,
                # One Task = one branch = one PR, regardless of how many Runs it
                # took to get here.
                remote_branch=tx.published_branch or tx.branch,
                title=task.title,
                # Only a branch we have already published may be force-pushed.
                force=bool(tx.published_branch))
        except PublishError as exc:
            if exc.fatal:
                await self._escalate(project, tx, EscalationReason.UNRECOVERABLE_ERROR,
                                     f"publishing failed and retrying cannot help: {exc}")
            else:
                tx.publish_attempts += 1
                await self.store.upsert_task_execution(tx)
                log.warning("publish failed for %s (attempt %d/%d): %s",
                            tx.external_task_id, tx.publish_attempts,
                            MAX_PUBLISH_ATTEMPTS, exc)
            return
        tx.pr_url = result.pr_url
        tx.published_branch = result.branch
        tx.publish_attempts = 0
        await self.store.upsert_task_execution(tx)
        await self._to_task(project, tx, T.IN_PR_REVIEW,
                            f"pull request {'opened' if result.created else 'updated'}")
        if self.report_status:
            await self._report(task, "in review", f"PR opened: {result.pr_url}")

    # -- reconciliation ----------------------------------------------------
    async def _apply(self, sx: SprintExecution, project: Project, plan: ReconcilePlan,
                     executions: list[TaskExecution]) -> list[TaskExecution]:
        for task in plan.discovered:
            tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                               provider=self.provider.name, external_task_id=task.id,
                               external_url=task.url, title=task.title,
                               priority=task.priority, state=T.DISCOVERED,
                               # Fixed at discovery, so raising the configured
                               # default later does not silently widen a ceiling a
                               # task is already running against.
                               budget=self._task_budget())
            await self.store.upsert_task_execution(tx)
            executions.append(tx)
            await self.bus.publish(PlatformEvent(
                kind=EventKind.TASK_DISCOVERED, project_id=project.id,
                data={"task_execution_id": tx.id, "external_task_id": task.id,
                      "title": task.title, "priority": task.priority}))

        for tx, task in plan.refreshed:
            # Cache refresh only. The provider's value was already used for ordering
            # this tick; this just keeps notifications and reports honest.
            tx.priority, tx.title = task.priority, task.title
            tx.updated_at = utcnow()
            await self.store.upsert_task_execution(tx)

        for drift in plan.drift:
            await self._handle_drift(project, drift)
        return executions

    async def _handle_drift(self, project: Project, drift: Drift) -> None:
        tx = drift.execution
        if drift.needs_human:
            await self._escalate(
                project, tx,
                drift.reason or EscalationReason.NEEDS_HUMAN_DECISION,
                f"task {drift.detail} while ShellMate was working on it "
                f"(branch {tx.branch or '-'}) — decide whether to keep the work")
            return
        # Nothing was produced; drop it quietly rather than nagging.
        await self._to_task(project, tx, T.CANCELLED, drift.detail)

    # -- dispatch ----------------------------------------------------------
    async def _start_task(self, sx: SprintExecution, project: Project,
                          tx: TaskExecution, task: TaskRef, sprint: SprintRef) -> None:
        if tx.state is T.DISCOVERED:
            await self._to_task(project, tx, T.READY, "ready to start")

        tx = await self.workspaces.ensure(tx, project, sprint.name, task)
        if not await self.workspaces.can_start_run(tx):
            return  # a Run already holds this Task's worktree

        subtasks = await self.provider.list_subtasks(task)
        await self._to_task(project, tx, T.IN_PROGRESS, "developer starting")
        await self._spawn_run(
            project, tx, task, AgentRole.DEVELOPER, title=task.title,
            prompt=developer_instructions(
                task, subtask_svc.for_prompt(subtask_svc.next_subtask(tx, subtasks))))
        if self.report_status:
            await self._report(task, "in progress",
                               f"ShellMate started work on branch {tx.branch}")

    def _run_budget(self, tx: TaskExecution) -> Budget:
        """The ceiling for one session inside a task.

        Capped by whatever the task has left, not just by the configured session
        ceiling: a task 90% through its allowance must not hand its reviewer a full
        fresh session budget. The task ceiling is still checked independently — this
        only stops a session being *started* with more headroom than the task has.
        """
        base = self.budget.run_budget() if self.budget else default_budget()
        if tx.budget.is_unlimited():
            return base
        spent = tx.usage.tokens_in + tx.usage.tokens_out
        if tx.budget.max_tokens is not None:
            remaining = max(0, tx.budget.max_tokens - spent)
            base.max_tokens = (remaining if base.max_tokens is None
                               else min(base.max_tokens, remaining))
        if tx.budget.max_cost_usd is not None:
            remaining_usd = max(0.0, tx.budget.max_cost_usd - tx.usage.cost_usd)
            base.max_cost_usd = (remaining_usd if base.max_cost_usd is None
                                 else min(base.max_cost_usd, remaining_usd))
        return base

    def _task_budget(self) -> Budget:
        return self.budget.task_budget() if self.budget else default_budget()

    async def _spawn_run(self, project: Project, tx: TaskExecution, task: TaskRef,
                         role: AgentRole, title: str, prompt: str = "") -> Run:
        """Create the work order + Run. The Scheduler picks the Run up from here."""
        order = Task(project_id=project.id, agent=project.default_agent,
                     title=f"[{role.value}] {title}"[:200],
                     prompt=prompt or task.description or task.title,
                     priority=tx.priority, state=TaskState.RUNNING)
        await self.store.add_task(order)

        run = Run(task_id=order.id, project_id=project.id,
                  agent=project.default_agent, budget=self._run_budget(tx),
                  role=role, task_execution_id=tx.id,
                  external_subtask_id=None,
                  branch=tx.branch, worktree_path=tx.worktree_path)
        await self.store.add_run(run)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.RUN_CREATED, run_id=run.id, task_id=order.id,
            project_id=project.id,
            data={"role": role.value, "task_execution_id": tx.id,
                  "external_task_id": tx.external_task_id}))
        return run

    # -- adoption ----------------------------------------------------------
    async def adopt(self, project: Project) -> int:
        """Rebuild sprint state after a restart.

        Nothing needs reconstructing in memory — the store holds it all — but a Task
        left mid-flight by a crash must not sit in a working state with no Run behind
        it, or the concurrency cap would leak slots forever.
        """
        adopted = 0
        for sx in await self.store.list_sprint_executions(project_id=project.id,
                                                          states=[X.ACTIVE, X.REPORTING]):
            for tx in await self.store.list_task_executions(sx.id):
                if tx.state not in fsm.TASK_WORKING_STATES:
                    continue
                if await self.workspaces.active_run(tx):
                    continue  # the Scheduler will adopt the Run itself
                await self._to_task(project, tx, T.READY,
                                    "no live run after restart; requeued")
                adopted += 1
        if adopted:
            log.info("orchestrator requeued %d tasks with no live run", adopted)
        return adopted

    # -- helpers -----------------------------------------------------------
    def _apply_config_to(self, sx: SprintExecution) -> None:
        if self.max_concurrent_tasks is not None:
            sx.max_concurrent_tasks = self.max_concurrent_tasks
        if self.mode is not None:
            sx.mode = self.mode

    def _config_differs_from(self, sx: SprintExecution) -> bool:
        return ((self.max_concurrent_tasks is not None
                 and sx.max_concurrent_tasks != self.max_concurrent_tasks)
                or (self.mode is not None and sx.mode is not self.mode))

    async def _ensure_sprint_execution(self, project: Project,
                                       sprint: SprintRef) -> SprintExecution:
        found = await self.store.find_sprint_execution(
            project.id, self.provider.name, sprint.id)
        if found:
            stale = (found.sprint_name != sprint.name
                     or found.sprint_goal != sprint.goal
                     or self._config_differs_from(found))
            if stale:
                found.sprint_name, found.sprint_goal = sprint.name, sprint.goal
                self._apply_config_to(found)
                await self.store.upsert_sprint_execution(found)
            return found
        sx = SprintExecution(project_id=project.id, provider=self.provider.name,
                             external_sprint_id=sprint.id, sprint_name=sprint.name,
                             sprint_goal=sprint.goal, started_at=utcnow(),
                             budget=(self.budget.sprint_budget() if self.budget
                                     else SprintBudget()))
        self._apply_config_to(sx)
        await self.store.upsert_sprint_execution(sx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.SPRINT_STARTED, project_id=project.id,
            data={"sprint_execution_id": sx.id, "external_sprint_id": sprint.id,
                  "name": sprint.name, "goal": sprint.goal}))
        return sx

    async def _quota_block(self, project: Project) -> str:
        """A spent quota window, expressed as a timestamp or "".

        Deliberately conservative: any provider we've seen hit a wall, whose reset is
        still in the future, blocks *new* Task starts. In-flight Tasks are untouched —
        their Supervisors already know how to wait and resume.
        """
        obs = await self.store.latest_quota_observation("anthropic")
        if obs and obs.reset_at and obs.reset_at > utcnow():
            return obs.reset_at.isoformat()
        return ""

    async def _report(self, task: TaskRef, status: str, note: str) -> None:
        try:
            await self.provider.report_status(task, status, note)
        except ScrumProviderError as exc:
            # Write-back is a courtesy. Never fail execution because a courtesy failed.
            log.warning("report_status failed for %s: %s", task.id, exc)

    async def _to_task(self, project: Project, tx: TaskExecution,
                       new: TaskExecutionState, note: str = "") -> None:
        old = tx.state
        tx.state = fsm.transition_task(tx.state, new)
        tx.updated_at = utcnow()
        await self.store.upsert_task_execution(tx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.TASK_EXEC_STATE, project_id=project.id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "from": old.value, "to": new.value, "note": note}))

    async def _to_sprint(self, sx: SprintExecution, new: SprintExecutionState,
                         note: str = "") -> None:
        old = sx.state
        sx.state = fsm.transition_sprint(sx.state, new)
        sx.updated_at = utcnow()
        if new is X.CLOSED:
            sx.closed_at = utcnow()
        await self.store.upsert_sprint_execution(sx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.SPRINT_STATE, project_id=sx.project_id,
            data={"sprint_execution_id": sx.id, "from": old.value, "to": new.value,
                  "note": note,
                  "progress": sprint_progress(
                      await self.store.list_task_executions(sx.id))}))

    async def _escalate(self, project: Project, tx: TaskExecution,
                        reason: EscalationReason, detail: str) -> None:
        await self.escalations.raise_for(tx, reason, detail)

    async def _note_pause(self, sx: SprintExecution, reason: str) -> None:
        await self.bus.publish(PlatformEvent(
            kind=EventKind.SPRINT_PROGRESS, project_id=sx.project_id,
            data={"sprint_execution_id": sx.id, "dispatch_paused": reason}))

    async def _pause_sprint(self, project: Project, reason: str) -> None:
        for sx in await self.store.list_sprint_executions(project_id=project.id,
                                                          states=[X.ACTIVE]):
            await self._to_sprint(sx, X.PAUSED, reason)
