"""Sprint planning decisions as pure functions (PLAN-v0.2 §6.1–§6.3).

The orchestrator tick is I/O — fetch from the provider, read the store, spawn Runs.
The *decisions* inside that tick are not, and they are where every subtle bug lives:
what counts as ready, what happens when a task vanishes, when the sprint should stop
spending. So they live here, take plain values, and return plans.

Two rules govern everything below, and both come from ADR-0011:

* **The provider is right.** Priority, title, and status are re-read every tick. A
  cached value in a ``TaskExecution`` is a display convenience, never an input to a
  decision.
* **Disappearance is not deletion.** A task that leaves the sprint while ShellMate is
  working on it has real work sitting on a real branch. That is a human's call.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from shellmate.core import fsm
from shellmate.core.models import (
    EscalationReason,
    SprintBudget,
    TaskExecution,
    TaskExecutionState,
    Usage,
)
from shellmate.core.scrum import TaskRef

T = TaskExecutionState

# A Task that has produced nothing yet can be dropped without asking anyone.
_UNSTARTED = frozenset({T.DISCOVERED, T.READY})


@dataclass
class Drift:
    """A Task execution whose external Task changed out from under us."""

    execution: TaskExecution
    kind: str                     # "vanished" | "completed_externally"
    detail: str = ""
    needs_human: bool = False
    reason: EscalationReason | None = None


@dataclass
class ReconcilePlan:
    """What one tick's comparison of provider state against stored state implies."""

    discovered: list[TaskRef] = field(default_factory=list)
    refreshed: list[tuple[TaskExecution, TaskRef]] = field(default_factory=list)
    drift: list[Drift] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.discovered or self.refreshed or self.drift)


def reconcile(tasks: list[TaskRef], executions: list[TaskExecution]) -> ReconcilePlan:
    """Compare what the tracker says now against what we were doing.

    ``tasks`` must be the provider's *complete* list for the sprint, including items
    it considers done or removed — absence is the signal we act on, so a filtered list
    would make every finished task look like it vanished.
    """
    plan = ReconcilePlan()
    by_id = {t.id: t for t in tasks}
    known = {tx.external_task_id for tx in executions}

    for task in tasks:
        if task.id not in known and task.is_executable():
            plan.discovered.append(task)

    for tx in executions:
        if tx.state in fsm.TASK_TERMINAL_STATES:
            continue
        task = by_id.get(tx.external_task_id)
        if task is None:
            plan.drift.append(_vanished(tx, "removed from the sprint"))
            continue
        if not task.is_executable():
            plan.drift.append(_vanished(
                tx, f"marked {task.state.value} in the tracker",
                kind="completed_externally"))
            continue
        if tx.priority != task.priority or tx.title != task.title:
            plan.refreshed.append((tx, task))
    return plan


def _vanished(tx: TaskExecution, detail: str, kind: str = "vanished") -> Drift:
    """Unstarted work is dropped; started work is escalated.

    The distinction is whether a branch exists. If an agent has written code, someone
    should look at it before it disappears — even if the tracker has moved on. Losing
    an hour of agent work silently is the kind of thing you only forgive once.
    """
    started = tx.state not in _UNSTARTED or bool(tx.branch)
    return Drift(execution=tx, kind=kind, detail=detail, needs_human=started,
                 reason=EscalationReason.NEEDS_HUMAN_DECISION if started else None)


# ── dispatch ────────────────────────────────────────────────────────────────
@dataclass
class DispatchPlan:
    ready: list[TaskExecution] = field(default_factory=list)
    holding: int = 0               # Tasks currently occupying a slot
    paused_reason: str = ""        # non-empty -> dispatch nothing this tick

    @property
    def paused(self) -> bool:
        return bool(self.paused_reason)


def occupies_slot(tx: TaskExecution) -> bool:
    """Whether this Task is spending quota right now.

    Waiting states are excluded deliberately: a Task parked five hours for a human
    decision, or sitting in PR review over a weekend, must not stop the rest of the
    sprint. This mirrors the Run-level rule that a quota wait holds no slot.
    """
    return tx.state in fsm.TASK_WORKING_STATES


def select_ready(executions: list[TaskExecution], tasks_by_id: dict[str, TaskRef], *,
                 max_concurrent: int = 2,
                 budget: SprintBudget | None = None,
                 usage: Usage | None = None,
                 quota_blocked_until: str = "") -> DispatchPlan:
    """Choose which Tasks to start, in the human's priority order.

    Priority comes from ``tasks_by_id`` — this tick's provider data — never from the
    stored execution, so a reprioritisation in the tracker takes effect immediately.
    Ordering ties break on external id so a sprint replays identically.
    """
    plan = DispatchPlan(holding=sum(1 for tx in executions if occupies_slot(tx)))

    if budget and usage is not None:
        violation = budget.exceeded_by(usage)
        if violation:
            # Pause dispatch; in-flight Tasks are left alone. Killing work already
            # paid for to save money is the wrong trade.
            plan.paused_reason = violation
            return plan

    if quota_blocked_until:
        # Starting a Task we cannot finish is worse than not starting it: a half-done
        # Task holds a branch, a worktree and a half-written ledger.
        plan.paused_reason = f"quota window is spent until {quota_blocked_until}"
        return plan

    slots = max_concurrent - plan.holding
    if slots <= 0:
        return plan

    candidates = [tx for tx in executions
                  if tx.state in (T.DISCOVERED, T.READY)
                  and tx.external_task_id in tasks_by_id]
    candidates.sort(key=lambda tx: (tasks_by_id[tx.external_task_id].priority,
                                    tx.external_task_id))
    plan.ready = candidates[:slots]
    return plan


def sprint_is_finished(executions: list[TaskExecution]) -> bool:
    """Every Task terminal, or parked somewhere only a human can move it.

    A sprint with three tasks waiting on human decisions is *finished as far as
    ShellMate is concerned* — reporting on it is more useful than spinning.
    """
    if not executions:
        return False
    return all(tx.state in fsm.TASK_TERMINAL_STATES
               or tx.state in fsm.TASK_WAIT_STATES for tx in executions)


def sprint_progress(executions: list[TaskExecution]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for tx in executions:
        counts[tx.state.value] = counts.get(tx.state.value, 0) + 1
    counts["total"] = len(executions)
    return counts
