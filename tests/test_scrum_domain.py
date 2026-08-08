"""Phase A: Scrum FSMs, execution persistence, and the system-of-record constraint."""

from __future__ import annotations

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core import fsm
from shellmate.core.models import (
    EscalationReason,
    Finding,
    FindingSeverity,
    FindingSource,
    OperatingMode,
    Project,
    ReviewCycle,
    ReviewKind,
    ReviewVerdict,
    SprintBudget,
    SprintExecution,
    SprintExecutionState,
    TaskExecution,
    TaskExecutionState,
    Usage,
)
from shellmate.core.scrum import (
    ScrumProvider,
    SubtaskRef,
    TaskProviderState,
    TaskRef,
    normalize_subtasks,
)

T = TaskExecutionState
X = SprintExecutionState


# ── Task execution FSM ──────────────────────────────────────────────────────
def test_every_task_state_has_a_transition_row():
    assert set(fsm.TASK_TRANSITIONS) == set(T)


def test_the_happy_path_through_a_task_is_legal():
    path = [T.DISCOVERED, T.READY, T.IN_PROGRESS, T.IN_REVIEW, T.PUBLISHING,
            T.IN_PR_REVIEW, T.AWAITING_MERGE, T.DONE]
    for cur, nxt in zip(path, path[1:], strict=False):
        assert fsm.transition_task(cur, nxt) is nxt


def test_both_review_loops_exist_and_are_closed():
    # local review loop
    assert fsm.can_task(T.IN_REVIEW, T.REWORK)
    assert fsm.can_task(T.REWORK, T.IN_REVIEW)
    # PR review loop
    assert fsm.can_task(T.IN_PR_REVIEW, T.PR_REWORK)
    assert fsm.can_task(T.PR_REWORK, T.IN_PR_REVIEW)


def test_in_progress_self_edge_carries_ordered_subtasks():
    assert fsm.can_task(T.IN_PROGRESS, T.IN_PROGRESS)


def test_every_active_state_can_escalate_to_a_human():
    for state in (T.READY, T.IN_PROGRESS, T.IN_REVIEW, T.REWORK, T.PUBLISHING,
                  T.IN_PR_REVIEW, T.PR_REWORK, T.MERGING):
        assert fsm.can_task(state, T.NEEDS_HUMAN), f"{state} cannot escalate"


def test_escalation_can_return_to_any_state_it_left():
    for state in (T.READY, T.IN_PROGRESS, T.IN_REVIEW, T.REWORK, T.PUBLISHING,
                  T.IN_PR_REVIEW, T.PR_REWORK, T.AWAITING_MERGE, T.MERGING):
        assert fsm.can_task(T.NEEDS_HUMAN, state)


def test_waiting_tasks_do_not_hold_a_concurrency_slot():
    """A task parked for a human must not stall the rest of the sprint."""
    assert T.NEEDS_HUMAN in fsm.TASK_WAIT_STATES
    assert T.AWAITING_MERGE in fsm.TASK_WAIT_STATES
    assert T.IN_PR_REVIEW in fsm.TASK_WAIT_STATES
    assert not (fsm.TASK_WAIT_STATES & fsm.TASK_WORKING_STATES)


def test_terminal_tasks_are_terminal_but_blocked_can_be_retried():
    assert fsm.TASK_TRANSITIONS[T.DONE] == frozenset()
    assert fsm.TASK_TRANSITIONS[T.CANCELLED] == frozenset()
    assert fsm.can_task(T.BLOCKED, T.READY)          # a human may unblock
    assert fsm.TASK_TERMINAL_STATES == frozenset({T.DONE, T.CANCELLED})


def test_illegal_task_transitions_raise():
    for cur, nxt in [(T.DISCOVERED, T.IN_PROGRESS),   # must become READY first
                     (T.DONE, T.IN_PROGRESS),
                     (T.IN_PROGRESS, T.AWAITING_MERGE),  # cannot skip review
                     (T.READY, T.IN_REVIEW)]:
        with pytest.raises(fsm.IllegalTransition):
            fsm.transition_task(cur, nxt)


# ── Sprint execution FSM ────────────────────────────────────────────────────
def test_sprint_lifecycle():
    path = [X.IDLE, X.ACTIVE, X.REPORTING, X.CLOSED]
    for cur, nxt in zip(path, path[1:], strict=False):
        assert fsm.transition_sprint(cur, nxt) is nxt
    assert fsm.can_sprint(X.ACTIVE, X.PAUSED) and fsm.can_sprint(X.PAUSED, X.ACTIVE)
    assert fsm.can_sprint(X.REPORTING, X.ACTIVE)   # a reopened task resumes the sprint
    with pytest.raises(fsm.IllegalTransition):
        fsm.transition_sprint(X.CLOSED, X.ACTIVE)


# ── read models ─────────────────────────────────────────────────────────────
def test_subtask_order_is_authoritative_and_deterministic():
    subs = [SubtaskRef(id="c", task_id="t", order=3, title="third"),
            SubtaskRef(id="a", task_id="t", order=1, title="first"),
            SubtaskRef(id="b", task_id="t", order=2, title="second")]
    assert [s.title for s in normalize_subtasks(subs)] == ["first", "second", "third"]
    # ties break by id so execution order never depends on provider whim
    tied = [SubtaskRef(id="z", task_id="t", order=1, title="z"),
            SubtaskRef(id="a", task_id="t", order=1, title="a")]
    assert [s.id for s in normalize_subtasks(tied)] == ["a", "z"]


def test_task_executability_excludes_only_done_and_removed():
    def t(state):
        return TaskRef(id="T", sprint_id="S", title="x", state=state)
    assert t(TaskProviderState.READY).is_executable()
    assert t(TaskProviderState.NEW).is_executable()
    assert t(TaskProviderState.IN_PROGRESS).is_executable()
    assert not t(TaskProviderState.DONE).is_executable()
    assert not t(TaskProviderState.REMOVED).is_executable()


def test_read_models_are_immutable():
    """They are per-tick snapshots, not entities. Mutating one would hide drift."""
    import dataclasses

    ref = TaskRef(id="T", sprint_id="S", title="x")
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.title = "changed"


# ── THE constraint (ADR-0011) ───────────────────────────────────────────────
def test_shellmate_owns_no_scrum_entities():
    """ShellMate must never become the system of record.

    Two structural guarantees: the schema has no Scrum tables, and the provider
    protocol has no verb that could author work.
    """
    import pathlib

    migrations = pathlib.Path(
        "src/shellmate/adapters/store/migrations").glob("*.sql")
    sql = "\n".join(m.read_text().lower() for m in migrations)
    for forbidden in ("create table if not exists sprints",
                      "create table if not exists subtasks",
                      "create table if not exists work_items"):
        assert forbidden not in sql, f"schema owns a Scrum entity: {forbidden}"

    verbs = {m for m in dir(ScrumProvider) if not m.startswith("_")}
    for authoring in ("create_task", "update_task", "delete_task", "create_sprint",
                      "set_priority", "decompose_task", "close_task"):
        assert authoring not in verbs, f"ScrumProvider can author work: {authoring}"


# ── persistence ─────────────────────────────────────────────────────────────
@pytest.fixture
async def store(tmp_path):
    s = SqliteStore(str(tmp_path / "scrum.db"))
    await s.connect()
    await s.migrate()
    p = Project(name="p", path=str(tmp_path))
    await s.upsert_project(p)
    yield s, p
    await s.close()


async def test_sprint_execution_round_trip_and_idempotent_start(store):
    s, project = store
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="2026-w31", sprint_name="Sprint 31",
                         sprint_goal="ship it", mode=OperatingMode.TEAM,
                         budget=SprintBudget(max_cost_usd=25.0))
    await s.upsert_sprint_execution(sx)

    back = await s.find_sprint_execution(project.id, "file", "2026-w31")
    assert back.id == sx.id and back.mode is OperatingMode.TEAM
    assert back.budget.max_cost_usd == 25.0

    # starting the same external sprint again must resume, not fork
    again = SprintExecution(project_id=project.id, provider="file",
                            external_sprint_id="2026-w31", sprint_name="Sprint 31 (again)")
    await s.upsert_sprint_execution(again)
    assert len(await s.list_sprint_executions()) == 1
    assert (await s.find_sprint_execution(project.id, "file", "2026-w31")).sprint_name \
        == "Sprint 31 (again)"


async def test_task_execution_round_trip_preserves_escalation_and_review_state(store):
    s, project = store
    sx = SprintExecution(project_id=project.id, provider="file", external_sprint_id="s1")
    await s.upsert_sprint_execution(sx)

    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id, provider="file",
                       external_task_id="T-1", title="Add caching", priority=10)
    tx.state = T.NEEDS_HUMAN
    tx.escalation_reason = EscalationReason.NEEDS_HUMAN_TO_HUMAN
    tx.escalation_detail = "reviewer asked why this approach"
    tx.state_before_escalation = T.IN_PR_REVIEW
    tx.review_iterations = 2
    tx.pr_review_iterations = 1
    tx.completed_subtask_ids = ["T-1.1"]
    tx.current_subtask_order = 2
    tx.usage.add(tokens_in=100, cost_usd=0.5)
    await s.upsert_task_execution(tx)

    back = await s.find_task_execution(sx.id, "T-1")
    assert back.escalation_reason is EscalationReason.NEEDS_HUMAN_TO_HUMAN
    assert back.state_before_escalation is T.IN_PR_REVIEW
    assert back.completed_subtask_ids == ["T-1.1"]
    assert back.review_iterations == 2 and back.pr_review_iterations == 1
    assert back.usage.cost_usd == pytest.approx(0.5)


async def test_reconcile_is_idempotent_one_execution_per_external_task(store):
    """The orchestrator upserts every task it sees, every tick, forever."""
    s, project = store
    sx = SprintExecution(project_id=project.id, provider="file", external_sprint_id="s1")
    await s.upsert_sprint_execution(sx)
    for _ in range(3):
        await s.upsert_task_execution(TaskExecution(
            sprint_execution_id=sx.id, project_id=project.id, provider="file",
            external_task_id="T-1", title="same task"))
    assert len(await s.list_task_executions(sx.id)) == 1


async def test_task_executions_list_in_human_priority_order(store):
    s, project = store
    sx = SprintExecution(project_id=project.id, provider="file", external_sprint_id="s1")
    await s.upsert_sprint_execution(sx)
    for ext, prio in [("T-3", 100), ("T-1", 1), ("T-2", 50)]:
        await s.upsert_task_execution(TaskExecution(
            sprint_execution_id=sx.id, project_id=project.id, provider="file",
            external_task_id=ext, priority=prio))
    assert [t.external_task_id for t in await s.list_task_executions(sx.id)] == \
        ["T-1", "T-2", "T-3"]


async def test_review_cycles_and_findings(store):
    s, project = store
    sx = SprintExecution(project_id=project.id, provider="file", external_sprint_id="s1")
    await s.upsert_sprint_execution(sx)
    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id, provider="file",
                       external_task_id="T-1")
    await s.upsert_task_execution(tx)

    cycle = ReviewCycle(task_execution_id=tx.id, iteration=1, kind=ReviewKind.LOCAL,
                        verdict=ReviewVerdict.CHANGES_REQUESTED, summary="cache bypassed")
    await s.add_review_cycle(cycle)
    await s.add_findings([
        Finding(review_cycle_id=cycle.id, severity=FindingSeverity.BLOCKING,
                source=FindingSource.AI_REVIEW, file="a.ts", line=8, message="bypass"),
        Finding(review_cycle_id=cycle.id, severity=FindingSeverity.ADVISORY,
                source=FindingSource.AI_REVIEW, file="b.ts", message="nit"),
    ])

    cycles = await s.list_review_cycles(tx.id)
    assert len(cycles) == 1 and cycles[0].verdict is ReviewVerdict.CHANGES_REQUESTED
    by_task = await s.list_findings(task_execution_id=tx.id)
    assert len(by_task) == 2
    assert sum(1 for f in by_task if f.severity is FindingSeverity.BLOCKING) == 1


async def test_migration_is_idempotent_on_an_existing_database(store):
    """v0.2 must upgrade a live v0.1.5 database without losing anything."""
    s, _ = store
    cur = await s.db.execute("SELECT COUNT(*) AS c FROM schema_migrations")
    applied = (await cur.fetchone())["c"]
    assert applied >= 3
    await s.migrate()
    cur = await s.db.execute("SELECT COUNT(*) AS c FROM schema_migrations")
    assert (await cur.fetchone())["c"] == applied


def test_sprint_budget_trips_on_cost_and_tokens():
    u = Usage()
    u.add(tokens_in=1000, tokens_out=500, cost_usd=30.0)
    assert SprintBudget(max_cost_usd=25.0).exceeded_by(u) is not None
    assert SprintBudget(max_cost_usd=50.0).exceeded_by(u) is None
    assert SprintBudget(max_tokens=1000).exceeded_by(u) is not None
