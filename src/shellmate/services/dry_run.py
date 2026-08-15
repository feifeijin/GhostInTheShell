"""What *would* happen, for zero tokens.

The expensive question about an autonomous system is not "does it run?" — it is
"is it about to do the right thing?", and until now the only way to find out was to
spend a quota window discovering the answer. This module answers it for nothing.

A dry run reads the sprint, reconciles it against stored execution state, computes
the dispatch decision, derives the branch name, and composes the **exact prompts**
the developer and reviewer agents would receive. Then it stops and prints.

**It is strictly read-only.** No store writes, no worktrees, no branches, no agent.
That is not a nicety: it means you can run it while the daemon is working, on a live
sprint, without perturbing anything. It is possible because Phase F put the
decisions in pure functions (`sprint_plan.reconcile`, `select_ready`) — the tick
does the I/O, and this borrows the thinking without the doing.

What it cannot tell you is whether the agent will do a good job. It tells you what
the agent will be *asked*, which is the part you control and the part that is worth
reading before you pay for the answer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from shellmate.core.events import utcnow
from shellmate.core.models import (
    AgentRole,
    Project,
    TaskExecution,
    TaskExecutionState,
)
from shellmate.core.ports import StateStore
from shellmate.core.scrum import ScrumProvider, SprintRef, SubtaskRef, TaskRef
from shellmate.services import subtasks as subtask_svc
from shellmate.services.roles import (
    REVIEWER_SYSTEM,
    developer_instructions,
    reviewer_instructions,
)
from shellmate.services.sprint_plan import occupies_slot, reconcile, select_ready
from shellmate.services.task_workspace import task_branch_name

log = logging.getLogger(__name__)

T = TaskExecutionState


@dataclass
class PlannedRun:
    """One agent session this sprint would start next."""

    task: TaskRef
    role: AgentRole
    branch: str
    prompt: str
    subtask: SubtaskRef | None = None
    is_new: bool = True          # False -> resuming an execution that already exists


@dataclass
class SprintPlan:
    sprint: SprintRef | None = None
    project: Project | None = None
    source: str = ""
    mode: str = "solo"
    max_concurrent: int = 2
    in_flight: int = 0
    paused_reason: str = ""
    would_start: list[PlannedRun] = field(default_factory=list)
    held_back: list[tuple[TaskRef, str]] = field(default_factory=list)
    drift: list[str] = field(default_factory=list)
    discovered: list[str] = field(default_factory=list)
    waiting_on_you: list[tuple[str, str]] = field(default_factory=list)
    gates: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: The ceiling each task would run under. Shown because this command exists to
    #: answer "is it about to do the right thing?", and *with how much rope* is part
    #: of that answer — a plan is the last moment to notice an unset ceiling before
    #: an overnight run rather than after one.
    budget: str = ""

    @property
    def sessions_remaining(self) -> int:
        """Agent sessions this sprint still needs, at an absolute minimum.

        One developer pass and one review pass per unfinished task. Real sprints cost
        more — rework rounds, subtasks and PR fixes each add sessions — so this is a
        floor, and it is reported as one. An estimate of *tokens* would be a guess
        dressed up as a number; a count of sessions is a fact.
        """
        return len(self.would_start) * 2 + len(self.held_back) * 2


async def plan_sprint(store: StateStore, provider: ScrumProvider,
                      project: Project, *, worktrees_dir: str = "",
                      include_prompts: bool = True,
                      only_task: str = "",
                      max_concurrent_tasks: int | None = None,
                      mode: str = "",
                      budget: str = "") -> SprintPlan:
    """Compute what the next orchestrator tick would do. Writes nothing."""
    plan = SprintPlan(project=project, gates=list(project.gates), budget=budget)

    sprint = await provider.get_active_sprint(project.path)
    if sprint is None:
        plan.warnings.append(
            f"no active sprint for {project.name} — the provider "
            f"({provider.name}) reports nothing to do")
        return plan
    plan.sprint = sprint
    plan.source = getattr(provider, "path", "") and str(provider.path) or provider.name

    tasks = await provider.list_tasks(sprint)
    by_id = {t.id: t for t in tasks}

    sx = await store.find_sprint_execution(project.id, provider.name, sprint.id)
    executions = await store.list_task_executions(sx.id) if sx else []
    # Config wins over the stored value, because the tick applies it before
    # dispatching: a plan showing "up to 2 at once" while the config says 1 would be
    # describing a sprint nobody is about to run.
    plan.mode = mode or (sx.mode.value if sx else "solo")
    plan.max_concurrent = (max_concurrent_tasks if max_concurrent_tasks is not None
                           else (sx.max_concurrent_tasks if sx else 2))

    # Reconcile exactly as the tick does — but these are pure functions, so nothing
    # is persisted and a running daemon is undisturbed.
    reconciled = reconcile(tasks, executions)
    plan.discovered = [f"{t.id} — {t.title}" for t in reconciled.discovered]
    plan.drift = [
        f"{d.execution.external_task_id} — {d.detail}"
        + (" (would escalate to you)" if d.needs_human else " (would be dropped)")
        for d in reconciled.drift]

    # A task that has never been seen has no execution row yet; model the ones the
    # tick would create, so the plan reflects the state *after* discovery.
    projected = list(executions) + [
        TaskExecution(sprint_execution_id=sx.id if sx else "pending",
                      project_id=project.id, provider=provider.name,
                      external_task_id=t.id, title=t.title, priority=t.priority)
        for t in reconciled.discovered]

    plan.in_flight = sum(1 for tx in projected if occupies_slot(tx))
    plan.waiting_on_you = [
        (tx.external_task_id,
         tx.escalation_detail or tx.state.value)
        for tx in projected
        if tx.state in (T.NEEDS_HUMAN, T.AWAITING_MERGE)]

    dispatch = select_ready(
        projected, by_id,
        max_concurrent=plan.max_concurrent,
        budget=sx.budget if sx else None,
        usage=sx.usage if sx else None,
        quota_blocked_until=await _quota_block(store))
    plan.paused_reason = dispatch.paused_reason

    ready_ids = {tx.external_task_id for tx in dispatch.ready}
    for tx in projected:
        task = by_id.get(tx.external_task_id)
        if task is None or tx.state in (T.DONE, T.CANCELLED):
            continue
        if tx.external_task_id in ready_ids:
            continue
        if tx.state in (T.DISCOVERED, T.READY):
            plan.held_back.append(
                (task, dispatch.paused_reason or
                 f"no free slot ({plan.in_flight}/{plan.max_concurrent} busy)"))

    for tx in dispatch.ready:
        task = by_id[tx.external_task_id]
        if only_task and task.id != only_task:
            continue
        subs = await provider.list_subtasks(task)
        nxt = subtask_svc.next_subtask(tx, subs)
        branch = tx.branch or task_branch_name(sprint.name, task)
        plan.would_start.append(PlannedRun(
            task=task, role=AgentRole.DEVELOPER, branch=branch,
            subtask=subtask_svc.for_prompt(nxt),
            is_new=not tx.branch,
            prompt=(developer_instructions(task, subtask_svc.for_prompt(nxt))
                    if include_prompts else "")))

    _add_warnings(plan, tasks)
    return plan


async def _quota_block(store: StateStore) -> str:
    obs = await store.latest_quota_observation("anthropic")
    if obs and obs.reset_at and obs.reset_at > utcnow():
        return obs.reset_at.isoformat()
    return ""


def _add_warnings(plan: SprintPlan, tasks: list[TaskRef]) -> None:
    """Things that are legal but probably not what the operator meant.

    Deliberately advisory. A dry run that refuses to print because it disapproves of
    your sprint would be worse than useless.
    """
    missing = [t.id for t in tasks if t.is_executable() and not t.acceptance_criteria]
    if missing:
        plan.warnings.append(
            f"no acceptance criteria on {', '.join(missing)} — the reviewer has "
            f"nothing to judge against, and this is the most common cause of an "
            f"'ambiguous requirement' escalation")
    thin = [t.id for t in tasks
            if t.is_executable() and len(t.description) < 80]
    if thin:
        plan.warnings.append(
            f"very short description on {', '.join(thin)} — the agent gets little "
            f"to work from")
    if not plan.gates:
        plan.warnings.append(
            "no gates configured for this project — nothing objective will check "
            "the agent's work before review")


# ── rendering ───────────────────────────────────────────────────────────────
def render(plan: SprintPlan, *, show_prompts: bool = True) -> str:
    lines: list[str] = []

    if plan.sprint is None:
        lines += ["(no active sprint)", ""]
        lines += [f"! {w}" for w in plan.warnings]
        return "\n".join(lines)

    s = plan.sprint
    lines.append(f"{s.name} [{s.state.value}]"
                 + (f" — {s.goal}" if s.goal else ""))
    lines.append(f"project {plan.project.name}  ·  mode {plan.mode}"
                 f"  ·  up to {plan.max_concurrent} task(s) at once")
    if plan.gates:
        lines.append(f"gates   {' · '.join(plan.gates)}")
    else:
        lines.append("gates   (none)")
    if plan.budget:
        lines.append(f"budget  {plan.budget}")
    lines.append("")

    if plan.discovered:
        lines.append("New to ShellMate this tick:")
        lines += [f"  + {d}" for d in plan.discovered]
        lines.append("")

    if plan.paused_reason:
        lines.append(f"DISPATCH PAUSED — {plan.paused_reason}")
        lines.append("")

    if plan.would_start:
        lines.append(f"Would start now ({plan.in_flight} already in flight):")
        for i, run in enumerate(plan.would_start, 1):
            verb = "start" if run.is_new else "continue"
            lines.append(f"  {i}. {run.task.id}  priority {run.task.priority}"
                         f"  —  {run.task.title}")
            lines.append(f"       {verb} as {run.role.value} on branch {run.branch}")
            if run.subtask is not None:
                lines.append(f"       subtask {run.subtask.order}: {run.subtask.title}")
        lines.append("")
    elif not plan.paused_reason:
        lines.append("Would start now: nothing")
        lines.append("")

    if plan.held_back:
        lines.append("Held back:")
        lines += [f"  - {t.id}  {t.title[:44]}  ({why})" for t, why in plan.held_back]
        lines.append("")

    if plan.waiting_on_you:
        lines.append("Already waiting on you:")
        lines += [f"  - {tid}  {detail[:70]}" for tid, detail in plan.waiting_on_you]
        lines.append("")

    if plan.drift:
        lines.append("The tracker changed under us:")
        lines += [f"  ! {d}" for d in plan.drift]
        lines.append("")

    lines.append(f"Cost floor: at least {plan.sessions_remaining} agent session(s) "
                 f"to finish this sprint")
    lines.append("  (one developer + one reviewer pass per task; rework rounds, "
                 "subtasks and")
    lines.append("   PR fixes each add more. Token counts are not predictable and "
                 "are not guessed here.)")

    if plan.warnings:
        lines.append("")
        lines.append("Worth a look before you start:")
        lines += [f"  ! {w}" for w in plan.warnings]

    if show_prompts:
        for run in plan.would_start:
            lines += ["", "─" * 72,
                      f"DEVELOPER PROMPT — {run.task.id} ({len(run.prompt)} chars)",
                      "─" * 72, run.prompt]
            review = reviewer_instructions(run.task, diff_summary="")
            lines += ["", "─" * 72,
                      f"REVIEWER PROMPT — {run.task.id} ({len(review)} chars)",
                      f"(sent after the developer finishes, with the diff attached; "
                      f"the reviewer's system prompt adds {len(REVIEWER_SYSTEM)} "
                      f"chars on top)",
                      "─" * 72, review]

    lines += ["", "Nothing was written. No worktree, no branch, no agent, no tokens."]
    return "\n".join(lines)
