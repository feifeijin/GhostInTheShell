"""Phase F (I/O half): the orchestrator tick against a real store and a real repo.

The pure decisions live in `test_sprint_plan.py`. What is proved here is that a tick
*persists* those decisions correctly and is safe to run over and over — because in
production it runs every few seconds, forever, across daemon restarts.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import EventKind, utcnow
from shellmate.core.models import (
    AgentRole,
    EscalationReason,
    Project,
    QuotaObservation,
    RunState,
    SprintExecutionState,
    TaskExecutionState,
)
from shellmate.core.scrum import (
    ScrumProviderError,
    SprintRef,
    SprintState,
    SubtaskRef,
    TaskProviderState,
    TaskRef,
)
from shellmate.services.bus import EventBus
from shellmate.services.orchestrator import SprintOrchestrator
from shellmate.services.task_coordinator import TaskCoordinator
from shellmate.services.task_workspace import TaskWorkspace
from shellmate.services.workspace import WorkspaceManager, run_git

T = TaskExecutionState
X = SprintExecutionState


class FakeScrum:
    """An in-memory tracker the test can mutate between ticks — which is exactly
    what a human with a browser does to a real one."""

    name = "fake-scrum"

    def __init__(self, tasks=None):
        self.sprint = SprintRef(id="s1", name="Sprint 31", goal="Ship the tools page",
                                state=SprintState.ACTIVE)
        self.tasks = list(tasks or [])
        self.subtasks: dict[str, list[SubtaskRef]] = {}
        self.reports: list[tuple[str, str, str]] = []
        self.fail_with: ScrumProviderError | None = None

    async def available(self):
        return True, "ok"

    async def get_active_sprint(self, project_ref):
        if self.fail_with:
            raise self.fail_with
        return self.sprint

    async def list_tasks(self, sprint):
        return list(self.tasks)

    async def list_subtasks(self, task):
        return list(self.subtasks.get(task.id, []))

    async def report_status(self, task, status, note="", links=None):
        self.reports.append((task.id, status, note))


def ref(id_, *, priority=100, title="", state=TaskProviderState.READY) -> TaskRef:
    return TaskRef(id=id_, sprint_id="s1", title=title or f"Task {id_}",
                   description=f"do {id_}", priority=priority, state=state)


@pytest.fixture
async def env(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    await run_git("init", "-q", cwd=str(repo))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(repo))
    await run_git("config", "user.name", "T", cwd=str(repo))
    await run_git("config", "user.email", "t@t", cwd=str(repo))
    (repo / "README.md").write_text("x\n")
    await run_git("add", "-A", cwd=str(repo))
    await run_git("commit", "-qm", "init", cwd=str(repo))

    store = SqliteStore(str(tmp_path / "f.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(repo), default_agent="mock")
    await store.upsert_project(project)

    workspace = WorkspaceManager(str(tmp_path / "worktrees"))
    bus = EventBus(store)
    scrum = FakeScrum()

    def make(**kw):
        return SprintOrchestrator(store, bus, scrum, TaskWorkspace(store, workspace),
                                  **kw)

    yield store, project, scrum, make
    await store.close()


async def _executions(store, sx_id=None):
    return await store.list_task_executions(sx_id)


def _approve(worktree: str) -> None:
    """Sync helper — keeps blocking file I/O out of the async test bodies."""
    Path(worktree, ".shellmate").mkdir(parents=True, exist_ok=True)
    Path(worktree, ".shellmate", "REVIEW.json").write_text(
        '{"verdict": "approved", "findings": []}')


# ── the basic tick ──────────────────────────────────────────────────────────
async def test_first_tick_starts_the_sprint_and_discovers_its_tasks(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A", priority=1), ref("B", priority=2)]

    await make().tick(project)

    sprints = await store.list_sprint_executions(project_id=project.id)
    assert len(sprints) == 1
    sx = sprints[0]
    assert sx.state is X.ACTIVE and sx.sprint_name == "Sprint 31"
    assert sx.external_sprint_id == "s1"

    executions = await _executions(store, sx.id)
    assert {tx.external_task_id for tx in executions} == {"A", "B"}


async def test_a_tick_is_idempotent(env):
    """It runs every few seconds forever; drift here would be catastrophic."""
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    orch = make()

    await orch.tick(project)
    await orch.tick(project)
    await orch.tick(project)

    assert len(await store.list_sprint_executions(project_id=project.id)) == 1
    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    assert len(await _executions(store, sx.id)) == 1
    # one Task, one Run — repeated ticks must not spawn a second agent
    assert len(await store.list_runs()) == 1


async def test_dispatch_creates_a_branch_a_work_order_and_a_developer_run(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A", title="Add the tools page")]
    scrum.subtasks["A"] = [SubtaskRef(id="A-1", task_id="A", order=1, title="markup")]

    await make().tick(project)

    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    tx = (await _executions(store, sx.id))[0]
    assert tx.state is T.IN_PROGRESS
    assert tx.branch == "agent/sprint-31/a-add-the-tools-page"
    assert tx.worktree_path

    run = (await store.list_runs())[0]
    assert run.role is AgentRole.DEVELOPER
    assert run.task_execution_id == tx.id
    assert run.worktree_path == tx.worktree_path      # the Run inherits the Task's tree

    order = await store.get_task(run.task_id)
    assert order.title.startswith("[developer]")      # a work order, not a backlog item


async def test_priority_is_honoured_and_the_cap_is_respected(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("LOW", priority=90), ref("HIGH", priority=1),
                   ref("MID", priority=50)]

    await make().tick(project)          # default cap is 2

    runs = await store.list_runs()
    assert len(runs) == 2
    started = set()
    for run in runs:
        tx = await store.get_task_execution(run.task_execution_id)
        started.add(tx.external_task_id)
    assert started == {"HIGH", "MID"}


async def test_a_finished_developer_run_leads_to_a_reviewer_run_next_tick(env):
    """The coordinator is wired in: the tick advances in-flight work, not just new."""
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    orch = make(coordinator=TaskCoordinator(store, EventBus(store)))
    await orch.tick(project)

    run = (await store.list_runs())[0]
    run.state = RunState.COMPLETED
    await store.update_run(run)

    await orch.tick(project)

    runs = await store.list_runs()
    assert len(runs) == 2
    assert runs[1].role is AgentRole.REVIEWER
    assert runs[1].worktree_path == runs[0].worktree_path   # one Task, one tree
    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    assert (await _executions(store, sx.id))[0].state is T.IN_REVIEW


async def test_without_a_publisher_an_approved_task_stops_at_awaiting_merge(env):
    """No remote configured is not a failure — it is 'merge it yourself'."""
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    orch = make(coordinator=TaskCoordinator(store, EventBus(store)))
    await orch.tick(project)

    async def finish_runs():
        for run in await store.list_runs():
            if run.state is not RunState.COMPLETED:
                run.state = RunState.COMPLETED
                await store.update_run(run)

    sx = (await store.list_sprint_executions(project_id=project.id))[0]

    await finish_runs()                      # developer done
    await orch.tick(project)                 # -> reviewer dispatched, verdict cleared

    tx = (await _executions(store, sx.id))[0]
    assert tx.state is T.IN_REVIEW
    _approve(tx.worktree_path)

    await finish_runs()                      # reviewer done
    await orch.tick(project)                 # approved -> publish -> nowhere to push

    tx = (await _executions(store, sx.id))[0]
    assert tx.state is T.AWAITING_MERGE


# ── the tracker changes under us ────────────────────────────────────────────
async def test_a_task_removed_before_it_started_disappears_quietly(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A", priority=1), ref("B", priority=2), ref("C", priority=3)]
    orch = make()
    await orch.tick(project)            # A and B start; C stays READY/DISCOVERED

    scrum.tasks = [t for t in scrum.tasks if t.id != "C"]
    await orch.tick(project)

    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    by_id = {tx.external_task_id: tx for tx in await _executions(store, sx.id)}
    assert by_id["C"].state is T.CANCELLED
    kinds = [e.kind for e in await store.tail_events(50)]
    assert EventKind.HUMAN_INTERVENTION_REQUIRED not in kinds


async def test_a_task_removed_mid_flight_escalates_instead_of_dying(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    orch = make()
    await orch.tick(project)

    scrum.tasks = []
    await orch.tick(project)

    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    tx = (await _executions(store, sx.id))[0]
    assert tx.state is T.NEEDS_HUMAN
    assert tx.escalation_reason is EscalationReason.NEEDS_HUMAN_DECISION
    assert tx.branch in tx.escalation_detail          # tells the human where the work is
    assert tx.state_before_escalation is T.IN_PROGRESS

    events = await store.tail_events(50)
    assert any(e.kind == EventKind.HUMAN_INTERVENTION_REQUIRED for e in events)


async def test_a_reprioritised_task_takes_effect_on_the_next_tick(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A", priority=1), ref("B", priority=2), ref("C", priority=3)]
    orch = make()
    await orch.tick(project)                      # A, B start

    scrum.tasks = [ref("A", priority=1), ref("B", priority=2), ref("C", priority=0)]
    await orch.tick(project)

    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    by_id = {tx.external_task_id: tx for tx in await _executions(store, sx.id)}
    assert by_id["C"].priority == 0               # cache refreshed from the provider
    assert by_id["C"].state in (T.DISCOVERED, T.READY)   # still capped out, not lost


# ── pausing ─────────────────────────────────────────────────────────────────
async def test_a_spent_quota_window_stops_new_tasks_but_not_the_sprint(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    await store.add_quota_observation(QuotaObservation(
        provider="anthropic", reset_at=utcnow() + timedelta(hours=2), window="5h"))

    plan = await make().tick(project)

    assert plan.paused and "quota" in plan.paused_reason
    assert await store.list_runs() == []
    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    assert sx.state is X.ACTIVE                   # paused dispatch, not a paused sprint


async def test_an_expired_quota_observation_does_not_block_forever(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    await store.add_quota_observation(QuotaObservation(
        provider="anthropic", reset_at=utcnow() - timedelta(minutes=5), window="5h"))

    plan = await make().tick(project)
    assert not plan.paused and len(await store.list_runs()) == 1


async def test_no_active_sprint_is_not_an_error(env):
    store, project, scrum, make = env
    scrum.sprint = None
    plan = await make().tick(project)
    assert plan.paused_reason == "no active sprint"
    assert await store.list_sprint_executions(project_id=project.id) == []


# ── restart ─────────────────────────────────────────────────────────────────
async def test_adoption_requeues_a_task_whose_run_died_with_the_daemon(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    orch = make()
    await orch.tick(project)

    # simulate a hard crash: the Run row never reached a terminal state and no
    # supervisor exists any more
    run = (await store.list_runs())[0]
    run.state = RunState.FAILED
    await store.update_run(run)

    assert await orch.adopt(project) == 1
    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    tx = (await _executions(store, sx.id))[0]
    assert tx.state is T.READY                    # dispatchable again, slot released


async def test_adoption_leaves_a_task_alone_when_its_run_is_still_alive(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    orch = make()
    await orch.tick(project)

    assert await orch.adopt(project) == 0
    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    assert (await _executions(store, sx.id))[0].state is T.IN_PROGRESS


async def test_the_same_task_resumes_on_its_original_branch_after_a_restart(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    orch = make()
    await orch.tick(project)
    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    first_branch = (await _executions(store, sx.id))[0].branch

    run = (await store.list_runs())[0]
    run.state = RunState.FAILED
    await store.update_run(run)
    await orch.adopt(project)
    await orch.tick(project)

    tx = (await _executions(store, sx.id))[0]
    assert tx.branch == first_branch              # one Task, one branch, one PR
    assert len(await store.list_runs()) == 2      # a second Run on the same tree


# ── write-back ──────────────────────────────────────────────────────────────
async def test_status_write_back_is_off_by_default(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    await make().tick(project)
    assert scrum.reports == []


async def test_opt_in_write_back_reports_execution_facts_only(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]
    await make(report_status=True).tick(project)

    assert len(scrum.reports) == 1
    task_id, status, note = scrum.reports[0]
    assert task_id == "A" and status == "in progress"
    assert "branch" in note
    # nothing in the report can change scope, title or priority
    assert "priority" not in note.lower() and "title" not in note.lower()


async def test_a_failing_write_back_never_fails_the_task(env):
    store, project, scrum, make = env
    scrum.tasks = [ref("A")]

    async def boom(task, status, note="", links=None):
        raise ScrumProviderError("tracker is read-only for this account")

    scrum.report_status = boom
    await make(report_status=True).tick(project)

    sx = (await store.list_sprint_executions(project_id=project.id))[0]
    assert (await _executions(store, sx.id))[0].state is T.IN_PROGRESS
