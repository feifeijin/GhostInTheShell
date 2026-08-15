"""Ceilings on what unattended work may spend.

The bug these exist for was not a broken check — `Budget.exceeded_by` worked from
v0.1 and was called on every usage event. The bug was that nothing ever *populated*
a budget, so every ceiling was None and the check was a no-op. A first real sprint
ran until the provider's quota stopped it, twice, on a task a human finished in one
sitting.

Two failures worth naming, because both are easy to reintroduce:

- **A run ceiling is not a task ceiling.** One task is a developer session, a
  reviewer session, a gate retry and two resumes. Checking only the current Run
  grants the full allowance once per Run, which for a review loop is several times
  over. `test_a_task_ceiling_counts_every_run` pins this.

- **Usage summed in Python drifts under load.** Two runs of the same sprint spend
  concurrently; a read-modify-write of the total loses whichever write lands first.
  A ceiling computed from a number that drifts *downward* is not a ceiling.
  `test_concurrent_runs_do_not_lose_each_others_tokens` pins that, and
  `test_upserting_a_task_execution_cannot_erase_usage` pins the subtler version
  where an ordinary state change quietly reverts the total.
"""

from __future__ import annotations

import asyncio

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import (
    Budget,
    Project,
    Run,
    SprintExecution,
    Task,
    TaskExecution,
    TaskExecutionState,
    Usage,
)
from shellmate.core.policy import budget_violation, task_budget_violation
from shellmate.services.config import BudgetConfig, Config, load_config


# ── where the numbers come from ─────────────────────────────────────────────
def test_by_default_nothing_is_capped():
    """The shipped default. Documented here so changing it is a deliberate act."""
    assert BudgetConfig().task_budget().is_unlimited()
    assert BudgetConfig().run_budget().is_unlimited()


def test_a_task_ceiling_applies_to_the_sessions_inside_it():
    """Otherwise one session could outspend the task it belongs to."""
    cfg = BudgetConfig(max_tokens=50_000)
    assert cfg.task_budget().max_tokens == 50_000
    assert cfg.run_budget().max_tokens == 50_000


def test_a_session_ceiling_can_be_tighter_but_is_not_the_task_ceiling():
    cfg = BudgetConfig(max_tokens=400_000, run_max_tokens=150_000)
    assert cfg.task_budget().max_tokens == 400_000
    assert cfg.run_budget().max_tokens == 150_000


def test_a_per_task_override_beats_both():
    cfg = BudgetConfig(max_tokens=400_000, run_max_tokens=150_000)
    assert cfg.run_budget(max_tokens=20_000).max_tokens == 20_000
    assert cfg.task_budget(max_tokens=20_000).max_tokens == 20_000


def test_cost_and_tokens_are_independent():
    cfg = BudgetConfig(max_cost_usd=5.0)
    assert cfg.task_budget().max_tokens is None
    assert cfg.task_budget().max_cost_usd == 5.0
    assert not cfg.task_budget().is_unlimited()


def test_config_file_sets_the_ceiling(tmp_path):
    path = tmp_path / "shellmate.toml"
    path.write_text("[budget]\nmax_tokens = 12_345\nsprint_max_cost_usd = 9.5\n")
    cfg = load_config(str(path))
    assert cfg.budget.task_budget().max_tokens == 12345
    assert cfg.budget.sprint_budget().max_cost_usd == 9.5


def test_the_sample_config_ships_with_a_ceiling(tmp_path):
    """A fresh install should not be uncapped by accident."""
    from shellmate.services.config import write_sample_config
    path = tmp_path / "shellmate.toml"
    write_sample_config(path)
    assert not load_config(str(path)).budget.task_budget().is_unlimited()


def test_describe_names_an_absent_ceiling_out_loud():
    assert "unlimited" in BudgetConfig().describe()
    assert "400,000 tok" in BudgetConfig(max_tokens=400_000).describe()


# ── the violation messages ──────────────────────────────────────────────────
def test_a_violation_says_which_scope_it_was():
    """"tokens 812,000 > budget 800,000" leaves you asking *whose* tokens."""
    budget = Budget(max_tokens=100)
    assert "task tokens" in budget.exceeded_by(Usage(tokens_in=101), scope="task")
    assert "run tokens" in budget.exceeded_by(Usage(tokens_in=101), scope="run")


def test_exactly_at_the_ceiling_is_not_over_it():
    assert Budget(max_tokens=100).exceeded_by(Usage(tokens_in=60, tokens_out=40)) is None
    assert Budget(max_tokens=100).exceeded_by(Usage(tokens_in=60, tokens_out=41))


def test_the_run_check_still_works():
    run = Run(task_id="t", project_id="p", agent="mock",
              budget=Budget(max_tokens=10), usage=Usage(tokens_in=11))
    assert "run tokens" in budget_violation(run)


def test_the_task_check_reads_the_task_total_not_the_runs():
    budget = Budget(max_tokens=100)
    assert task_budget_violation(budget, Usage(tokens_in=99)) is None
    assert task_budget_violation(budget, Usage(tokens_in=99, tokens_out=2))


# ── accumulating usage without losing any ───────────────────────────────────
@pytest.fixture
async def store(tmp_path):
    s = SqliteStore(str(tmp_path / "d.db"))
    await s.connect()
    await s.migrate()
    yield s
    await s.close()


async def make_tx(store, *, budget: Budget | None = None) -> TaskExecution:
    project = Project(name="app", path="/tmp/app")
    await store.upsert_project(project)
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1")
    await store.upsert_sprint_execution(sx)
    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                       provider="file", external_task_id="RS-1",
                       budget=budget or Budget())
    await store.upsert_task_execution(tx)
    return tx


async def test_usage_accumulates_across_runs(store):
    tx = await make_tx(store)
    await store.add_usage(task_execution_id=tx.id, tokens_in=100, cost_usd=0.5)
    total = await store.add_usage(task_execution_id=tx.id, tokens_out=50, cost_usd=0.25)

    assert (total.tokens_in, total.tokens_out) == (100, 50)
    assert total.cost_usd == pytest.approx(0.75)
    assert (await store.get_task_execution(tx.id)).usage.tokens_in == 100


async def test_concurrent_runs_do_not_lose_each_others_tokens(store):
    """The developer and the reviewer spend at the same time. Both must count."""
    tx = await make_tx(store)

    await asyncio.gather(*[
        store.add_usage(task_execution_id=tx.id, tokens_in=10) for _ in range(50)])

    assert (await store.get_task_execution(tx.id)).usage.tokens_in == 500


async def test_upserting_a_task_execution_cannot_erase_usage(store):
    """The subtle one: an ordinary state change reverting the total.

    The orchestrator holds a TaskExecution read at the top of a tick and writes it
    back after. If that write carried `usage`, every tick would rewind the total to
    whatever it was when the tick began — and the ceiling would never be reached.
    """
    tx = await make_tx(store)
    await store.add_usage(task_execution_id=tx.id, tokens_in=900)

    tx.state = TaskExecutionState.IN_PROGRESS      # stale copy: usage is still zero
    await store.upsert_task_execution(tx)

    fresh = await store.get_task_execution(tx.id)
    assert fresh.state is TaskExecutionState.IN_PROGRESS
    assert fresh.usage.tokens_in == 900, "an ordinary state write erased the total"


async def test_sprint_usage_accumulates_too(store):
    tx = await make_tx(store)
    await store.add_usage(task_execution_id=tx.id,
                          sprint_execution_id=tx.sprint_execution_id,
                          tokens_in=100, cost_usd=1.0)
    sx = await store.get_sprint_execution(tx.sprint_execution_id)
    assert sx.usage.tokens_in == 100 and sx.usage.cost_usd == pytest.approx(1.0)


async def test_a_zero_usage_event_writes_nothing(store):
    """Agents emit empty usage frames; each one should not cost a write."""
    tx = await make_tx(store)
    assert await store.add_usage(task_execution_id=tx.id) is None


async def test_a_task_ceiling_counts_every_run(store):
    """The review-loop case: three sessions, one allowance.

    Each session stays under a 400-token session ceiling. Together they pass the
    1,000-token task ceiling, and that is what has to be caught — a per-Run check
    would let this run forever.
    """
    tx = await make_tx(store, budget=Budget(max_tokens=1_000))

    violations = []
    for _ in range(3):                       # developer, reviewer, reviewer again
        total = await store.add_usage(task_execution_id=tx.id, tokens_in=400)
        violations.append(task_budget_violation(tx.budget, total))

    assert violations[0] is None and violations[1] is None
    assert "task tokens 1,200 > budget 1,000" in violations[2]


# ── the ceiling reaches the objects that spend ──────────────────────────────
async def test_a_queued_task_carries_its_own_ceiling(store):
    """`task submit --max-tokens` has to survive the round trip through SQLite."""
    project = Project(name="app", path="/tmp/app")
    await store.upsert_project(project)
    await store.add_task(Task(project_id=project.id, title="t", prompt="p",
                              max_tokens=777, max_cost_usd=1.25))

    got = (await store.list_tasks())[0]
    assert got.max_tokens == 777 and got.max_cost_usd == 1.25


async def test_a_task_without_an_override_stores_null_not_zero(store):
    """None means "use the default". Zero would mean "spend nothing" and stall."""
    project = Project(name="app", path="/tmp/app")
    await store.upsert_project(project)
    await store.add_task(Task(project_id=project.id, title="t", prompt="p"))
    assert (await store.list_tasks())[0].max_tokens is None


def test_the_scheduler_gives_a_queued_task_the_configured_ceiling():
    from shellmate.services.scheduler import Scheduler
    sched = Scheduler.__new__(Scheduler)
    sched.budget = BudgetConfig(max_tokens=1_000)

    plain = sched._budget_for(Task(project_id="p", title="t", prompt="p"))
    override = sched._budget_for(Task(project_id="p", title="t", prompt="p",
                                      max_tokens=25))
    assert plain.max_tokens == 1_000
    assert override.max_tokens == 25


def test_without_config_the_scheduler_stays_uncapped():
    """v0.1 behaviour, and what every existing test constructs."""
    from shellmate.services.scheduler import Scheduler
    sched = Scheduler.__new__(Scheduler)
    sched.budget = None
    assert sched._budget_for(Task(project_id="p", title="t", prompt="p")).is_unlimited()


def test_a_session_never_starts_with_more_headroom_than_its_task_has_left():
    """A task 90% spent must not hand its reviewer a full fresh allowance."""
    from shellmate.services.orchestrator import SprintOrchestrator
    orch = SprintOrchestrator.__new__(SprintOrchestrator)
    orch.budget = BudgetConfig(max_tokens=1_000, run_max_tokens=800)

    tx = TaskExecution(sprint_execution_id="sx", project_id="p", provider="file",
                       external_task_id="RS-1", budget=Budget(max_tokens=1_000),
                       usage=Usage(tokens_in=900))

    assert orch._run_budget(tx).max_tokens == 100


def test_a_task_already_over_its_ceiling_gets_a_zero_session():
    """Not a negative one, which `exceeded_by` would treat as instantly breached
    in a confusing way — and which no adapter could sensibly act on."""
    from shellmate.services.orchestrator import SprintOrchestrator
    orch = SprintOrchestrator.__new__(SprintOrchestrator)
    orch.budget = BudgetConfig(max_tokens=1_000)

    tx = TaskExecution(sprint_execution_id="sx", project_id="p", provider="file",
                       external_task_id="RS-1", budget=Budget(max_tokens=1_000),
                       usage=Usage(tokens_in=5_000))
    assert orch._run_budget(tx).max_tokens == 0


def test_an_uncapped_task_leaves_the_session_ceiling_alone():
    from shellmate.services.orchestrator import SprintOrchestrator
    orch = SprintOrchestrator.__new__(SprintOrchestrator)
    orch.budget = BudgetConfig(run_max_tokens=800)

    tx = TaskExecution(sprint_execution_id="sx", project_id="p", provider="file",
                       external_task_id="RS-1", usage=Usage(tokens_in=10_000))
    assert orch._run_budget(tx).max_tokens == 800


async def test_a_task_execution_keeps_the_ceiling_it_started_with(store):
    """Raising the configured default must not widen a ceiling mid-flight."""
    tx = await make_tx(store, budget=Budget(max_tokens=500))
    assert (await store.get_task_execution(tx.id)).budget.max_tokens == 500


def test_the_daemon_config_exposes_a_budget():
    """Wiring check: cfg.budget is what Scheduler and Orchestrator are handed."""
    assert isinstance(Config().budget, BudgetConfig)


# ── the other knob nothing was reading ──────────────────────────────────────
async def test_the_configured_concurrency_reaches_a_new_sprint(store):
    """`[scrum] max_concurrent_tasks` was defined, documented — and read by nothing.

    Same shape of bug as the budget: a value you can set, that looks like it works,
    and that the sprint quietly ignored in favour of the model default of 2. On a
    quota-limited account that is the difference between one task running and two
    running in parallel.
    """
    from shellmate.core.models import OperatingMode
    from shellmate.services.orchestrator import SprintOrchestrator

    orch = SprintOrchestrator.__new__(SprintOrchestrator)
    orch.max_concurrent_tasks, orch.mode = 1, OperatingMode.TEAM

    sx = SprintExecution(project_id="p", provider="file", external_sprint_id="s1")
    assert sx.max_concurrent_tasks == 2          # the default it would have kept
    orch._apply_config_to(sx)

    assert sx.max_concurrent_tasks == 1
    assert sx.mode is OperatingMode.TEAM


async def test_lowering_concurrency_mid_sprint_takes_effect(store):
    """Unlike a budget, this is applied on every tick rather than fixed at the
    start: dropping to 1 because the last sprint burned a quota window has to
    actually change something."""
    from shellmate.services.orchestrator import SprintOrchestrator

    orch = SprintOrchestrator.__new__(SprintOrchestrator)
    orch.max_concurrent_tasks, orch.mode = 1, None

    running = SprintExecution(project_id="p", provider="file",
                              external_sprint_id="s1", max_concurrent_tasks=2)
    assert orch._config_differs_from(running)
    orch._apply_config_to(running)
    assert running.max_concurrent_tasks == 1
    assert not orch._config_differs_from(running)


def test_an_unset_knob_leaves_the_sprint_alone():
    """Every existing test constructs an orchestrator without these."""
    from shellmate.services.orchestrator import SprintOrchestrator

    orch = SprintOrchestrator.__new__(SprintOrchestrator)
    orch.max_concurrent_tasks, orch.mode = None, None

    sx = SprintExecution(project_id="p", provider="file", external_sprint_id="s1",
                         max_concurrent_tasks=7)
    orch._apply_config_to(sx)
    assert sx.max_concurrent_tasks == 7
    assert not orch._config_differs_from(sx)


# ── end to end: the ceiling actually stops an agent ─────────────────────────
@pytest.fixture
async def live(tmp_path):
    """A supervisor with a mock agent, wired the way the daemon wires one."""
    from shellmate.adapters.agents.mock import MockAgentAdapter
    from shellmate.services.bus import EventBus
    from shellmate.services.checkpoint import Checkpointer
    from shellmate.services.notify import Notifier
    from shellmate.services.quota import QuotaTracker
    from shellmate.services.registry import AgentRegistry
    from shellmate.services.supervisor import Deps, SupervisorConfig
    from shellmate.services.workspace import WorkspaceManager, run_git

    repo = tmp_path / "project"
    repo.mkdir()
    await run_git("init", "-q", cwd=str(repo))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(repo))
    await run_git("config", "user.name", "T", cwd=str(repo))
    await run_git("config", "user.email", "t@t", cwd=str(repo))
    (repo / "README.md").write_text("x\n")
    await run_git("add", "-A", cwd=str(repo))
    await run_git("commit", "-qm", "init", cwd=str(repo))

    s = SqliteStore(str(tmp_path / "sm.db"))
    await s.connect()
    await s.migrate()
    bus = EventBus(s)
    workspace = WorkspaceManager(str(tmp_path / "worktrees"))
    registry = AgentRegistry()
    registry.register(MockAgentAdapter())
    deps = Deps(store=s, bus=bus, workspace=workspace,
                checkpointer=Checkpointer(s, workspace, bus),
                quota=QuotaTracker(s, bus, jitter_range_s=(0.0, 0.05)),
                notifier=Notifier(bus), registry=registry,
                transcripts_dir=str(tmp_path / "transcripts"),
                cfg=SupervisorConfig(poll_interval_s=0.03,
                                     event_wait_timeout_s=0.5,
                                     periodic_checkpoint_s=999, gate_timeout_s=30))
    project = Project(name="p", path=str(repo), gates=[])
    await s.upsert_project(project)
    yield s, deps, project
    await s.close()


async def _spend(live, scenario, *, task_budget: Budget, prior: Usage | None = None):
    """Run one session against a task that may already have spent something."""
    import json

    from shellmate.core.models import RunState, TaskState
    from shellmate.core.scrum import TaskRef
    from shellmate.services.supervisor import RunSupervisor
    from shellmate.services.task_workspace import TaskWorkspace

    store, deps, project = live
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1", sprint_name="Sprint 1")
    await store.upsert_sprint_execution(sx)
    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                       provider="file", external_task_id="RS-1", budget=task_budget)
    await store.upsert_task_execution(tx)
    # A sprint Run is dispatched into a Task-owned worktree; the supervisor refuses
    # to start one without it, and that refusal is load-bearing elsewhere.
    tx = await TaskWorkspace(store, deps.workspace).ensure(
        tx, project, sx.sprint_name,
        TaskRef(id="RS-1", sprint_id="s1", title="t", description="d"))
    if prior:
        await store.add_usage(task_execution_id=tx.id, tokens_in=prior.tokens_in,
                              tokens_out=prior.tokens_out, cost_usd=prior.cost_usd)

    task = Task(project_id=project.id, title="t",
                prompt=json.dumps({"scenario": scenario}), agent="mock")
    await store.add_task(task)
    task.state = TaskState.RUNNING
    await store.update_task(task)
    run = Run(task_id=task.id, project_id=project.id, agent="mock",
              task_execution_id=tx.id, branch=tx.branch,
              worktree_path=tx.worktree_path)
    await store.add_run(run)

    sup = RunSupervisor(run.id, deps)
    await asyncio.wait_for(sup.run_loop(), timeout=15)
    return (await store.get_run(run.id), await store.get_task_execution(tx.id),
            RunState, TaskState)


async def test_a_task_that_has_already_spent_its_allowance_stops_at_once(live):
    """The case that matters: this session is cheap, but the task is out of room.

    Nothing in the Run's own budget would catch this — the Run has spent 100
    tokens against no ceiling of its own. Only the task total does.
    """
    run, tx, RunState, TaskState = await _spend(
        live,
        [{"usage": {"tokens_in": 100}}, {"output": "keeps going"}, {"done": "finished"}],
        task_budget=Budget(max_tokens=500),
        prior=Usage(tokens_in=450))

    assert run.state is RunState.FAILED
    assert "task tokens 550 > budget 500" in (run.error or "")
    assert run.attempt == 1, "a budget failure is the operator's ceiling, not a flake"


async def test_a_task_inside_its_allowance_is_left_alone(live):
    run, tx, RunState, _ = await _spend(
        live,
        [{"usage": {"tokens_in": 100}}, {"done": "finished"}],
        task_budget=Budget(max_tokens=500))

    assert run.state is RunState.COMPLETED
    assert tx.usage.tokens_in == 100, "the run's spend was never rolled up to the task"


async def test_usage_reaches_the_task_even_when_nothing_is_capped(live):
    """The sprint report reads tx.usage. Before this it was always zero."""
    _, tx, _, _ = await _spend(
        live,
        [{"usage": {"tokens_in": 30, "tokens_out": 12, "cost_usd": 0.4}},
         {"done": "finished"}],
        task_budget=Budget())

    assert (tx.usage.tokens_in, tx.usage.tokens_out) == (30, 12)
    assert tx.usage.cost_usd == pytest.approx(0.4)
