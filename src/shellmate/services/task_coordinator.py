"""TaskCoordinator: advancing one Task execution from its Runs (PLAN-v0.2 §6.1 step 6).

The Supervisor knows how to run an agent. The Orchestrator knows which Tasks should
be running. This is the layer between: given a Task whose last Run has finished, what
is the next thing to do?

It is written as a **state-driven advance**, not as a callback from the Supervisor.
That is deliberate. A callback fires once and is lost if the daemon dies between the
Run finishing and the Task being updated; recomputing from persisted state on every
tick cannot lose anything, and is idempotent by construction. The cost is a few
seconds of latency, which for a five-hour sprint is not a cost.

Every path out of here is one of four things: start another Run, publish, ask a
human, or finish. There is no fifth option, and there is deliberately no path that
retries forever.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent, utcnow
from shellmate.core.models import (
    AgentRole,
    EscalationReason,
    OperatingMode,
    Project,
    ReviewKind,
    ReviewVerdict,
    RunState,
    SprintExecution,
    TaskExecution,
    TaskExecutionState,
)
from shellmate.core.ports import StateStore, VcsProvider
from shellmate.core.scrum import SprintRef, TaskRef
from shellmate.services import review as review_svc
from shellmate.services import subtasks as subtask_svc
from shellmate.services.bus import EventBus
from shellmate.services.escalation import EscalationService, prompt_suffix
from shellmate.services.ledger import Ledger
from shellmate.services.pr_loop import PrAction, decide
from shellmate.services.roles import developer_instructions, reviewer_instructions

log = logging.getLogger(__name__)

T = TaskExecutionState

MAX_REVIEW_ITERATIONS = 3
MAX_PR_ITERATIONS = 3

#: Run states meaning "this Run is over and told us something".
_FINISHED = (RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED)


def _already_handled(tx, run) -> bool:
    """Has a human already dealt with this failed Run?

    A resolved failure does not stop being the newest Run — nothing replaces it
    until a new one starts. Without this the coordinator re-escalates on the same
    row every tick, so resolving produces an identical prompt seconds later and the
    Task can never leave the boundary.

    The comparison is by time: the human resolved *after* this Run ended, so they
    were looking at it when they decided.
    """
    return bool(tx.resumed_at and run.updated_at and tx.resumed_at >= run.updated_at)


@dataclass
class Advance:
    """What the coordinator decided. Returned so the orchestrator can log and test."""

    action: str                      # "waiting" | "run" | "publish" | "escalate" | "done"
    detail: str = ""
    role: AgentRole | None = None
    prompt: str = ""
    next_state: TaskExecutionState | None = None
    escalation: EscalationReason | None = None


class TaskCoordinator:
    def __init__(self, store: StateStore, bus: EventBus,
                 vcs: VcsProvider | None = None,
                 escalations: EscalationService | None = None) -> None:
        self.store = store
        self.bus = bus
        self.vcs = vcs
        # One object owns the Human Boundary; the coordinator only decides *when*.
        self.escalations = escalations or EscalationService(store, bus)

    # -- entry point -------------------------------------------------------
    async def advance(self, project: Project, sx: SprintExecution, tx: TaskExecution,
                      task: TaskRef, sprint: SprintRef,
                      subtasks: list | None = None) -> Advance:
        """Decide and apply the next step for one Task. Safe to call every tick."""
        if tx.state in fsm.TASK_TERMINAL_STATES or tx.state in (T.NEEDS_HUMAN, T.BLOCKED):
            return Advance("waiting", f"task is {tx.state.value}")

        runs = await self.store.list_runs(task_execution_id=tx.id)
        live = [r for r in runs if r.state not in _FINISHED]
        if live:
            return Advance("waiting", f"run {live[0].id} is {live[0].state.value}")

        last = runs[-1] if runs else None

        if tx.state in (T.IN_PROGRESS, T.REWORK, T.PR_REWORK) and last is not None:
            if last.state is RunState.FAILED and not _already_handled(tx, last):
                return await self._escalate(
                    project, tx, EscalationReason.UNRECOVERABLE_ERROR,
                    f"the {last.role.value} run failed: {last.error or 'no detail'}")
            if last.state is RunState.FAILED:
                # The human resolved this failure; the failed Run is simply the most
                # recent one and will stay that way until a new Run replaces it.
                # Escalating on it again would bounce the Task straight back to the
                # boundary — resolve, escalate, resolve, with nothing in between.
                await self._to(project, tx, T.IN_PROGRESS,
                               "retrying after the failure was resolved")
                return Advance(
                    "run", "human resolved the failure; starting a fresh run",
                    role=last.role or AgentRole.DEVELOPER,
                    prompt=developer_instructions(
                        task, subtask_svc.for_prompt(
                            subtask_svc.next_subtask(tx, subtasks or [])))
                    + prompt_suffix(tx))
            if last.state is RunState.CANCELLED:
                await self._to(project, tx, T.CANCELLED, "run cancelled")
                return Advance("done", "cancelled")

        handler = {
            T.IN_PROGRESS: self._after_developer,
            T.REWORK: self._after_rework,
            T.IN_REVIEW: self._after_review,
            T.PUBLISHING: self._publish,
            T.IN_PR_REVIEW: self._poll_pr,
            T.PR_REWORK: self._after_pr_rework,
        }.get(tx.state)
        if handler is None:
            return Advance("waiting", f"nothing to do in {tx.state.value}")
        return await handler(project, sx, tx, task, sprint, subtasks or [])

    # -- developer ---------------------------------------------------------
    async def _after_developer(self, project, sx, tx, task, sprint,
                               subtasks) -> Advance:
        """A developer Run finished. Next subtask, or hand it to the reviewer."""
        runs = await self.store.list_runs(task_execution_id=tx.id)
        last = runs[-1] if runs else None
        if last is not None and last.state is RunState.COMPLETED:
            current = subtask_svc.next_subtask(tx, subtasks)
            tx = subtask_svc.mark_complete(tx, subtask_svc.for_prompt(current))
            await self.store.upsert_task_execution(tx)

        nxt = subtask_svc.next_subtask(tx, subtasks)
        if nxt is not None:
            # Self-edge: same Task, same branch, next unit of work.
            await self._to(project, tx, T.IN_PROGRESS,
                           f"subtask {nxt.order}: {nxt.title}"[:120])
            return Advance("run", f"next subtask {nxt.id}", role=AgentRole.DEVELOPER,
                           prompt=developer_instructions(
                               task, subtask_svc.for_prompt(nxt),
                               self._ledger(tx)) + prompt_suffix(tx),
                           next_state=T.IN_PROGRESS)

        await self._to(project, tx, T.IN_REVIEW, "all subtasks done; reviewing")
        return self._review_request(tx, task)

    async def _after_rework(self, project, sx, tx, task, sprint, subtasks) -> Advance:
        """A fix Run finished — always back to the reviewer, never straight to publish.

        Letting a fix skip re-review would make the iteration bound meaningless: the
        loop exists precisely to check that the fix worked.
        """
        await self._to(project, tx, T.IN_REVIEW, "rework done; re-reviewing")
        return self._review_request(tx, task)

    def _review_request(self, tx: TaskExecution, task: TaskRef) -> Advance:
        review_svc.clear_verdict(tx.worktree_path or "")
        findings = [f"{f}" for f in []]
        return Advance("run", "review pass", role=AgentRole.REVIEWER,
                       prompt=reviewer_instructions(task, diff_summary="",
                                                    previous_findings=findings),
                       next_state=T.IN_REVIEW)

    # -- reviewer ----------------------------------------------------------
    async def _after_review(self, project, sx, tx, task, sprint, subtasks) -> Advance:
        """Read the verdict the reviewer wrote. Fails closed (ADR-0005)."""
        parsed = review_svc.read_verdict(tx.worktree_path or "", "")
        tx.review_iterations += 1
        cycle = review_svc.build_cycle(tx, parsed, tx.review_iterations,
                                       kind=ReviewKind.LOCAL)
        await self.store.add_review_cycle(cycle)
        if parsed.findings:
            for finding in parsed.findings:
                finding.review_cycle_id = cycle.id
            await self.store.add_findings(parsed.findings)
        await self.store.upsert_task_execution(tx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.REVIEW_COMPLETED, project_id=project.id,
            data={"task_execution_id": tx.id, "verdict": parsed.verdict.value,
                  "iteration": tx.review_iterations,
                  "blocking": len(parsed.blocking), "advisory": len(parsed.advisory)}))

        if not parsed.requires_rework():
            await self._to(project, tx, T.PUBLISHING, "review approved")
            return Advance("publish", "approved", next_state=T.PUBLISHING)

        if review_svc.iterations_exhausted(tx, MAX_REVIEW_ITERATIONS):
            return await self._escalate(
                project, tx, EscalationReason.REVIEW_ITERATIONS_EXHAUSTED,
                f"{tx.review_iterations} review rounds without convergence; "
                f"last verdict: {parsed.summary or parsed.parse_error}")

        if parsed.verdict is ReviewVerdict.ERROR:
            log.warning("task %s: unreadable review verdict (%s); reworking",
                        tx.external_task_id, parsed.parse_error)
        await self._to(project, tx, T.REWORK, f"round {tx.review_iterations}")
        return Advance("run", "rework from findings", role=AgentRole.DEVELOPER,
                       prompt=review_svc.rework_instructions(parsed) + prompt_suffix(tx),
                       next_state=T.REWORK)

    # -- publish and the PR loop -------------------------------------------
    async def _publish(self, project, sx, tx, task, sprint, subtasks) -> Advance:
        """Publishing itself is done by the Publisher against the Task's last Run.

        The coordinator only records the outcome, so that a push that fails for a
        transient reason retries on the next tick (PUBLISHING has a self-edge) while
        a fatal one stops and asks.
        """
        if tx.pr_url:
            await self._to(project, tx, T.IN_PR_REVIEW, "pull request open")
            return Advance("waiting", "pull request already open",
                           next_state=T.IN_PR_REVIEW)
        return Advance("publish", "ready to push", next_state=T.PUBLISHING)

    async def _poll_pr(self, project, sx, tx, task, sprint, subtasks) -> Advance:
        if self.vcs is None or not tx.published_branch:
            return Advance("waiting", "no vcs provider configured")

        state = await self.vcs.pr_state(project.path, tx.published_branch)
        comments = await self.vcs.pr_reviews(project.path, tx.published_branch)
        cycle = review_svc.build_cycle(
            tx, review_svc.from_findings([], "pull request feedback"),
            tx.pr_review_iterations + 1, kind=ReviewKind.PR)

        decision = decide(state, comments, mode=sx.mode,
                          policy=project.merge_policy,
                          iteration=tx.pr_review_iterations,
                          max_iterations=MAX_PR_ITERATIONS,
                          review_cycle_id=cycle.id,
                          local_gates_passed=bool(project.gates))

        if decision.action is PrAction.WAIT:
            return Advance("waiting", decision.reason)

        if decision.action is PrAction.DONE:
            await self._to(project, tx, T.DONE, "merged")
            await self.bus.publish(PlatformEvent(
                kind=EventKind.PR_MERGED, project_id=project.id,
                data={"task_execution_id": tx.id, "pr_url": tx.pr_url}))
            return Advance("done", "merged", next_state=T.DONE)

        if decision.action is PrAction.ESCALATE:
            await self._record_pr_findings(cycle, decision)
            return await self._escalate(
                project, tx, decision.escalation or EscalationReason.NEEDS_HUMAN_DECISION,
                decision.reason, draft=decision.draft, mode=sx.mode)

        if decision.action is PrAction.REWORK:
            await self._record_pr_findings(cycle, decision)
            tx.pr_review_iterations += 1
            await self.store.upsert_task_execution(tx)
            await self._to(project, tx, T.PR_REWORK, decision.reason)
            parsed = review_svc.from_findings(decision.findings, decision.reason)
            return Advance("run", decision.reason, role=AgentRole.DEVELOPER,
                           prompt=review_svc.rework_instructions(parsed) + prompt_suffix(tx),
                           next_state=T.PR_REWORK)

        if decision.action is PrAction.MERGE:
            await self._to(project, tx, T.MERGING, decision.reason)
            result = await self.vcs.merge(project.path, tx.published_branch,
                                          method=project.merge_method)
            if result.merged:
                await self._to(project, tx, T.DONE, result.detail)
                return Advance("done", "merged automatically", next_state=T.DONE)
            return await self._escalate(
                project, tx, EscalationReason.MERGE_AUTHORITY,
                f"auto-merge was refused by the remote: {result.detail}")

        # AWAIT_MERGE. This *is* an intervention — it is the single most common one —
        # so it is recorded as such, or the sprint report would claim ShellMate needed
        # nobody while every task sat waiting for a human to press Merge.
        #
        # It does not become NEEDS_HUMAN: AWAITING_MERGE is its own wait state, holds
        # no concurrency slot, and keeps polling, so the human merging in the browser
        # is enough. Requiring `needs-me resolve` on top would be busywork.
        if tx.state is not T.AWAITING_MERGE:
            await self._to(project, tx, T.AWAITING_MERGE, decision.reason)
            await self.escalations.note_needed(
                tx, decision.escalation or EscalationReason.MERGE_AUTHORITY,
                decision.reason)
        return Advance("waiting", decision.reason,
                       escalation=decision.escalation, next_state=T.AWAITING_MERGE)

    async def _after_pr_rework(self, project, sx, tx, task, sprint,
                               subtasks) -> Advance:
        """A PR fix Run finished: re-publish, which pushes to the same branch and
        updates the same pull request.

        The state change is left to the publisher — moving to IN_PR_REVIEW here and
        again on publish would be a self-transition the FSM rightly rejects, and
        claiming "awaiting review" before the push has landed would be a lie.
        """
        return Advance("publish", "re-push after PR feedback",
                       next_state=T.IN_PR_REVIEW)

    async def _record_pr_findings(self, cycle, decision) -> None:
        if not decision.findings:
            return
        await self.store.add_review_cycle(cycle)
        await self.store.add_findings(decision.findings)

    # -- helpers -----------------------------------------------------------
    def _ledger(self, tx: TaskExecution) -> str:
        if not tx.worktree_path:
            return ""
        try:
            return Ledger(tx.worktree_path).read()
        except OSError:
            return ""

    async def _to(self, project: Project, tx: TaskExecution,
                  new: TaskExecutionState, note: str = "") -> None:
        old = tx.state
        tx.state = fsm.transition_task(tx.state, new)
        tx.updated_at = utcnow()
        await self.store.upsert_task_execution(tx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.TASK_EXEC_STATE, project_id=project.id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "from": old.value, "to": new.value, "note": note}))

    async def _escalate(self, project: Project, tx: TaskExecution,
                        reason: EscalationReason, detail: str,
                        draft: str = "", mode=None) -> Advance:
        await self.escalations.raise_for(tx, reason, detail, draft,
                                         mode or OperatingMode.SOLO)
        return Advance("escalate", detail, escalation=reason, next_state=T.NEEDS_HUMAN)
