"""Phase F (pure half): reconciliation against the tracker, and dispatch selection.

Everything here exercises the rule that makes v0.2 different from v0.1: **the tracker
is the system of record**. Priority is re-read every tick, and a task that disappears
is not a task that is finished.
"""

from __future__ import annotations

from shellmate.core.models import (
    EscalationReason,
    SprintBudget,
    TaskExecution,
    TaskExecutionState,
    Usage,
)
from shellmate.core.scrum import TaskProviderState, TaskRef
from shellmate.services.sprint_plan import (
    occupies_slot,
    reconcile,
    select_ready,
    sprint_is_finished,
    sprint_progress,
)

T = TaskExecutionState


def ref(id_: str, *, priority=100, title="", state=TaskProviderState.READY) -> TaskRef:
    return TaskRef(id=id_, sprint_id="s1", title=title or f"Task {id_}",
                   priority=priority, state=state)


def ex(external_id: str, *, state=T.DISCOVERED, priority=100, title="",
       branch=None) -> TaskExecution:
    return TaskExecution(sprint_execution_id="sx", project_id="p", provider="file",
                         external_task_id=external_id, state=state, priority=priority,
                         title=title or f"Task {external_id}", branch=branch)


# ── reconciliation ──────────────────────────────────────────────────────────
def test_new_tracker_tasks_are_discovered_once():
    plan = reconcile([ref("A"), ref("B")], [ex("A")])
    assert [t.id for t in plan.discovered] == ["B"]

    # second tick, nothing new
    assert reconcile([ref("A"), ref("B")], [ex("A"), ex("B")]).discovered == []


def test_tasks_the_tracker_considers_finished_are_never_picked_up():
    plan = reconcile([ref("A", state=TaskProviderState.DONE),
                      ref("B", state=TaskProviderState.REMOVED)], [])
    assert plan.discovered == []


def test_a_reprioritised_task_refreshes_its_cache():
    tx = ex("A", priority=100)
    plan = reconcile([ref("A", priority=1, title="Renamed")], [tx])
    assert plan.refreshed and plan.refreshed[0][1].priority == 1
    assert plan.drift == []


def test_an_unstarted_task_that_vanishes_is_dropped_quietly():
    plan = reconcile([], [ex("A", state=T.READY)])
    assert len(plan.drift) == 1
    assert plan.drift[0].needs_human is False


def test_a_task_with_work_on_a_branch_escalates_when_it_vanishes():
    """The tracker moved on; the code did not. A human decides what happens to it."""
    plan = reconcile([], [ex("A", state=T.IN_PROGRESS, branch="agent/s/A")])
    drift = plan.drift[0]
    assert drift.needs_human is True
    assert drift.reason is EscalationReason.NEEDS_HUMAN_DECISION
    assert "removed from the sprint" in drift.detail


def test_even_a_ready_task_escalates_once_it_owns_a_branch():
    """State alone is not the test — produced work is."""
    plan = reconcile([], [ex("A", state=T.READY, branch="agent/s/A")])
    assert plan.drift[0].needs_human is True


def test_a_task_marked_done_in_the_tracker_mid_flight_is_reported_as_such():
    plan = reconcile([ref("A", state=TaskProviderState.DONE)],
                     [ex("A", state=T.IN_PROGRESS, branch="b")])
    drift = plan.drift[0]
    assert drift.kind == "completed_externally" and drift.needs_human is True
    assert "marked done" in drift.detail


def test_terminal_executions_are_left_alone_when_their_task_disappears():
    plan = reconcile([], [ex("A", state=T.DONE), ex("B", state=T.CANCELLED)])
    assert plan.drift == []


# ── dispatch selection ──────────────────────────────────────────────────────
def test_dispatch_follows_the_humans_priority_not_the_cached_one():
    """The whole point of re-reading: a 3am reprioritisation takes effect now."""
    executions = [ex("A", priority=1), ex("B", priority=50)]
    by_id = {"A": ref("A", priority=90), "B": ref("B", priority=2)}
    plan = select_ready(executions, by_id, max_concurrent=1)
    assert [tx.external_task_id for tx in plan.ready] == ["B"]


def test_ties_break_deterministically_so_a_sprint_replays_the_same():
    by_id = {"B": ref("B"), "A": ref("A"), "C": ref("C")}
    plan = select_ready([ex("B"), ex("A"), ex("C")], by_id, max_concurrent=3)
    assert [tx.external_task_id for tx in plan.ready] == ["A", "B", "C"]


def test_dispatch_fills_only_the_free_slots():
    executions = [ex("A", state=T.IN_PROGRESS), ex("B"), ex("C")]
    plan = select_ready(executions, {"B": ref("B"), "C": ref("C")}, max_concurrent=2)
    assert plan.holding == 1 and len(plan.ready) == 1


def test_waiting_tasks_do_not_hold_a_slot():
    """A task parked for a human decision must not stall the sprint."""
    for parked in (T.NEEDS_HUMAN, T.AWAITING_MERGE, T.IN_PR_REVIEW, T.BLOCKED):
        assert occupies_slot(ex("A", state=parked)) is False
    for busy in (T.IN_PROGRESS, T.IN_REVIEW, T.REWORK, T.PUBLISHING, T.MERGING):
        assert occupies_slot(ex("A", state=busy)) is True


def test_a_full_sprint_dispatches_nothing_without_error():
    executions = [ex("A", state=T.IN_PROGRESS), ex("B", state=T.IN_REVIEW), ex("C")]
    plan = select_ready(executions, {"C": ref("C")}, max_concurrent=2)
    assert plan.ready == [] and plan.paused is False


def test_an_exceeded_budget_pauses_dispatch_but_never_kills_running_work():
    executions = [ex("A", state=T.IN_PROGRESS), ex("B")]
    plan = select_ready(executions, {"B": ref("B")},
                        budget=SprintBudget(max_cost_usd=1.0),
                        usage=Usage(cost_usd=4.2))
    assert plan.paused and "budget" in plan.paused_reason
    assert plan.ready == []
    assert plan.holding == 1              # the running task is untouched


def test_a_spent_quota_window_stops_new_tasks_starting():
    """A half-done task costs more than an unstarted one."""
    plan = select_ready([ex("A")], {"A": ref("A")},
                        quota_blocked_until="2026-08-08T17:00:00+00:00")
    assert plan.paused and "quota" in plan.paused_reason
    assert plan.ready == []


def test_an_execution_whose_task_left_the_sprint_is_never_dispatched():
    plan = select_ready([ex("A"), ex("GONE")], {"A": ref("A")}, max_concurrent=5)
    assert [tx.external_task_id for tx in plan.ready] == ["A"]


# ── sprint completion ───────────────────────────────────────────────────────
def test_a_sprint_is_finished_when_nothing_is_left_for_shellmate_to_do():
    assert sprint_is_finished([ex("A", state=T.DONE), ex("B", state=T.NEEDS_HUMAN)])
    assert not sprint_is_finished([ex("A", state=T.DONE), ex("B", state=T.IN_PROGRESS)])
    assert not sprint_is_finished([])     # an empty sprint hasn't started, not ended


def test_progress_counts_states_for_reporting():
    counts = sprint_progress([ex("A", state=T.DONE), ex("B", state=T.DONE),
                              ex("C", state=T.IN_PROGRESS)])
    assert counts["DONE"] == 2 and counts["IN_PROGRESS"] == 1 and counts["total"] == 3
