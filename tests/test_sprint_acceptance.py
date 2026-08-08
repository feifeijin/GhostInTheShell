"""Phase I — the acceptance test. This phase *is* the test.

A whole sprint, from a hand-written `.shellmate/sprint.yaml` to a Demo Brief, driven
by the real orchestrator, the real coordinator, the real scheduler and real git
worktrees. Only two things are simulated: the agent (MockAgent, scripted per role)
and the code host (a fake VcsProvider). Everything between them is production code.

What each scenario is really asking:

* **Solo** — can it finish a sprint on its own? Three tasks, one with ordered
  subtasks, one that fails review twice, one that gets PR feedback.
* **Team** — does it stop where it must? A colleague's question must reach a human
  and must not be answered by the machine.
* **Quota** — does a wall pause rather than fail? A sprint that dies at the 5-hour
  boundary is the exact problem ShellMate was built to solve.
* **Restart** — does a crash lose anything? A task mid-flight must come back on the
  same branch with its history intact.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from shellmate.adapters.agents.mock import MockAgentAdapter
from shellmate.adapters.scrum.file import FileScrumProvider
from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import EventKind, utcnow
from shellmate.core.models import (
    AgentRole,
    EscalationReason,
    OperatingMode,
    Project,
    QuotaObservation,
    RunState,
    SprintExecutionState,
    TaskExecutionState,
)
from shellmate.core.ports import MergeResult, PrState, PublishResult, ReviewComment
from shellmate.services.bus import EventBus
from shellmate.services.checkpoint import Checkpointer
from shellmate.services.escalation import EscalationService
from shellmate.services.notify import Notifier
from shellmate.services.orchestrator import SprintOrchestrator
from shellmate.services.publish import Publisher
from shellmate.services.quota import QuotaTracker
from shellmate.services.registry import AgentRegistry
from shellmate.services.scheduler import Scheduler
from shellmate.services.sprint_report import build, compute_metrics
from shellmate.services.supervisor import Deps, SupervisorConfig
from shellmate.services.task_coordinator import TaskCoordinator
from shellmate.services.task_workspace import TaskWorkspace
from shellmate.services.workspace import WorkspaceManager, run_git

T = TaskExecutionState
X = SprintExecutionState

SPRINT_YAML = """
sprint:
  id: "2026-w31"
  name: "Sprint 31"
  goal: "Ship the tools page"
  state: active
tasks:
  - id: "T-1"
    title: "Add a Tools link to the toolbar"
    description: "Add the link and the page behind it"
    acceptance_criteria: "Link visible; routes to /tools"
    priority: 10
    state: ready
    subtasks:
      - id: "T-1.1"
        order: 1
        title: "Add the toolbar button"
      - id: "T-1.2"
        order: 2
        title: "Create the tools page"
  - id: "T-2"
    title: "Fix the pagination off-by-one"
    description: "Last page shows one item too few"
    acceptance_criteria: "Last page complete"
    priority: 20
    state: ready
  - id: "T-3"
    title: "Cache the profile lookup"
    description: "Repeated lookups hit the database"
    acceptance_criteria: "One query per request"
    priority: 30
    state: ready
"""


class FakeHost:
    """A code host that remembers one PR per branch — enough to prove the loop."""

    name = "fake-host"

    def __init__(self):
        self.prs: dict[str, str] = {}
        self.states: dict[str, PrState] = {}
        self.comments: dict[str, list[ReviewComment]] = {}
        self.merged: list[str] = []
        self.pushes: list[str] = []

    async def available(self):
        return True, "ok"

    async def push(self, repo_path, local_branch, remote_branch, remote="origin",
                   force=False):
        self.pushes.append(remote_branch)

    async def open_or_update_pr(self, repo_path, head, base, title, body):
        created = head not in self.prs
        self.prs.setdefault(head, f"https://fake/pull/{len(self.prs) + 1}")
        return PublishResult(branch=head, pr_url=self.prs[head], created=created,
                             detail="opened" if created else "updated")

    async def pr_status(self, repo_path, head):
        return {"available": True, "failing": [], "pending": 0}

    async def pr_state(self, repo_path, head):
        if head in self.merged:
            return PrState(exists=True, state="merged", url=self.prs.get(head, ""))
        return self.states.get(head, PrState(
            exists=True, state="open", url=self.prs.get(head, ""), mergeable=True,
            checks_total=2, approvals=1))

    async def pr_reviews(self, repo_path, head):
        return list(self.comments.get(head, []))

    async def merge(self, repo_path, head, method="squash"):
        self.merged.append(head)
        return MergeResult(merged=True, detail="merged", sha="deadbeef")


def approve(summary="looks right"):
    return {"review": {"verdict": "approved", "summary": summary}}


def request_changes(message):
    return {"review": {"verdict": "changes_requested", "summary": "not yet",
                       "findings": [{"severity": "blocking", "message": message}]}}


class Script:
    """Chooses a MockAgent scenario from the run's context.

    Keeps per-task counters so "fail review twice, then pass" is expressible without
    the test having to drive the loop by hand — which is the point: the *system* must
    drive the loop.
    """

    def __init__(self):
        self.reviews: dict[str, int] = {}
        self.failing_task = ""
        self.review_failures = 0
        self.calls: list[tuple[str, str]] = []

    def __call__(self, ctx):
        external = str(ctx.extra.get("external_task_id")
                       or ctx.task.title)  # title carries the role + task title
        role = ctx.run.role
        self.calls.append((role.value, ctx.task.title))

        if role is AgentRole.REVIEWER:
            key = ctx.run.task_execution_id or ""
            self.reviews[key] = self.reviews.get(key, 0) + 1
            if (self.failing_task and self.failing_task in ctx.task.title
                    and self.reviews[key] <= self.review_failures):
                return [{"output": "found a problem"},
                        request_changes("the cache is bypassed on retry"),
                        {"done": "review written"}]
            return [{"output": "reviewing"}, approve(), {"done": "review written"}]

        return [{"output": f"working on {external}"},
                {"write": {"path": f"work/{abs(hash(ctx.task.title)) % 9999}.txt",
                           "content": ctx.task.title}},
                {"usage": {"tokens_in": 100, "tokens_out": 50, "cost_usd": 0.01}},
                {"done": "implemented"}]


@pytest.fixture
async def sprint(tmp_path):
    repo = tmp_path / "project"
    (repo / ".shellmate").mkdir(parents=True)
    (repo / ".shellmate" / "sprint.yaml").write_text(SPRINT_YAML)
    (repo / "README.md").write_text("x\n")
    await run_git("init", "-q", cwd=str(repo))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(repo))
    await run_git("config", "user.name", "T", cwd=str(repo))
    await run_git("config", "user.email", "t@t", cwd=str(repo))
    await run_git("add", "-A", cwd=str(repo))
    await run_git("commit", "-qm", "init", cwd=str(repo))

    store = SqliteStore(str(tmp_path / "i.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="proj", path=str(repo), default_agent="mock", publish=True)
    await store.upsert_project(project)

    rig = Rig(store, project, tmp_path)
    await rig.setup()
    yield rig
    await rig.teardown()


class Rig:
    """The real wiring, minus the signal handling and the channels."""

    def __init__(self, store, project, tmp_path):
        self.store = store
        self.project = project
        self.tmp_path = tmp_path
        self.bus = EventBus(store)
        self.script = Script()
        self.host = FakeHost()

    async def setup(self, mode=OperatingMode.SOLO):
        workspace = WorkspaceManager(str(self.tmp_path / "worktrees"))
        registry = AgentRegistry()
        self.agent = MockAgentAdapter(scenario_for=self.script)
        registry.register(self.agent)
        self.notifier = Notifier(self.bus)
        self.publisher = Publisher(self.store, self.bus, self.host)
        deps = Deps(store=self.store, bus=self.bus, workspace=workspace,
                    checkpointer=Checkpointer(self.store, workspace, self.bus),
                    quota=QuotaTracker(self.store, self.bus, jitter_range_s=(0.0, 0.0)),
                    notifier=self.notifier, registry=registry,
                    transcripts_dir=str(self.tmp_path / "transcripts"),
                    cfg=SupervisorConfig(poll_interval_s=0.02,
                                         event_wait_timeout_s=2.0),
                    publisher=self.publisher)
        self.scheduler = Scheduler(deps, max_concurrent=4, tick_s=0.02)
        self.coordinator = TaskCoordinator(self.store, self.bus, vcs=self.host)
        self.orch = SprintOrchestrator(
            self.store, self.bus, FileScrumProvider(),
            TaskWorkspace(self.store, workspace), notifier=self.notifier,
            coordinator=self.coordinator, publisher=self.publisher,
            artifacts_dir=str(self.tmp_path / "data"))
        self.mode = mode

    async def teardown(self):
        await self.scheduler.stop()
        await self.store.close()

    async def sx(self):
        sprints = await self.store.list_sprint_executions(project_id=self.project.id)
        return sprints[0] if sprints else None

    async def executions(self):
        sx = await self.sx()
        return await self.store.list_task_executions(sx.id) if sx else []

    async def by_id(self):
        return {tx.external_task_id: tx for tx in await self.executions()}

    async def drive(self, ticks=60, settle=0.05):
        """Run orchestrator ticks and let the scheduler work between them.

        Ticking explicitly rather than starting the orchestrator's own loop keeps the
        test deterministic while exercising exactly the same code path.
        """
        await self.scheduler.start()
        for _ in range(ticks):
            sx = await self.sx()
            if sx is not None and sx.mode is not self.mode:
                sx.mode = self.mode
                await self.store.upsert_sprint_execution(sx)
            await self.orch.tick(self.project)
            await asyncio.sleep(settle)
            if await self._settled():
                break
        await self.scheduler.stop()

    async def _settled(self):
        executions = await self.executions()
        if not executions:
            return False
        runs = await self.store.list_runs()
        busy = [r for r in runs if r.state not in (RunState.COMPLETED, RunState.FAILED,
                                                   RunState.CANCELLED)]
        return not busy and all(
            tx.state in (T.DONE, T.CANCELLED, T.NEEDS_HUMAN, T.AWAITING_MERGE)
            for tx in executions)


# ── Solo Mode: can it finish a sprint on its own? ───────────────────────────
async def test_a_solo_sprint_runs_to_completion(sprint):
    sprint.script.failing_task = "Cache the profile lookup"
    sprint.script.review_failures = 2          # T-3 fails review twice, then passes

    await sprint.drive()

    by_id = await sprint.by_id()
    assert set(by_id) == {"T-1", "T-2", "T-3"}
    for external_id, tx in by_id.items():
        assert tx.state is T.AWAITING_MERGE, f"{external_id} ended in {tx.state.value}"
        assert tx.pr_url, f"{external_id} has no pull request"

    # one Task, one branch, one PR — no matter how many runs it took
    branches = {tx.branch for tx in by_id.values()}
    assert len(branches) == 3
    assert len(sprint.host.prs) == 3


async def test_ordered_subtasks_ran_one_at_a_time_in_the_humans_order(sprint):
    await sprint.drive()
    tx = (await sprint.by_id())["T-1"]
    assert tx.completed_subtask_ids == ["T-1.1", "T-1.2"]

    developer_runs = [r for r in await sprint.store.list_runs(task_execution_id=tx.id)
                      if r.role is AgentRole.DEVELOPER]
    assert len(developer_runs) == 2          # one run per subtask, same branch
    assert {r.branch for r in developer_runs} == {tx.branch}


async def test_a_task_that_fails_review_twice_still_converges(sprint):
    sprint.script.failing_task = "Cache the profile lookup"
    sprint.script.review_failures = 2

    await sprint.drive()

    tx = (await sprint.by_id())["T-3"]
    assert tx.review_iterations == 3         # two rejections, then approval
    assert tx.state is T.AWAITING_MERGE      # it got there in the end
    cycles = await sprint.store.list_review_cycles(tx.id)
    assert [c.verdict.value for c in cycles] == ["changes_requested",
                                                 "changes_requested", "approved"]
    findings = await sprint.store.list_findings(task_execution_id=tx.id)
    assert any("cache is bypassed" in f.message for f in findings)


async def test_pr_feedback_produces_a_fix_and_re_pushes_the_same_pr(sprint):
    await sprint.drive()
    tx = (await sprint.by_id())["T-2"]
    pushes_before = len(sprint.host.pushes)

    # a reviewer leaves a concrete, mechanical comment
    sprint.host.comments[tx.published_branch] = [
        ReviewComment(id="c1", author="dana", body="missing a null check here",
                      file="a.py", line=4)]
    tx.state = T.IN_PR_REVIEW
    await sprint.store.upsert_task_execution(tx)

    await sprint.drive(ticks=20)

    tx = (await sprint.by_id())["T-2"]
    assert tx.pr_review_iterations >= 1
    assert len(sprint.host.pushes) > pushes_before
    assert len(sprint.host.prs) == 3          # updated, never a second PR


async def test_the_sprint_reports_itself_when_it_stops_moving(sprint):
    await sprint.drive()

    sx = await sprint.sx()
    assert sx.state is X.REPORTING

    demo, retro = await build(sprint.store, sx)
    assert "Sprint 31" in demo and "Ship the tools page" in demo
    assert "Add a Tools link" in demo
    assert "that button is yours" in demo      # honest about what is left
    assert "not conclusions" in retro

    artifacts = Path(sprint.tmp_path / "data" / "sprints" / "sprint-31")
    assert (artifacts / "DEMO.md").exists() and (artifacts / "RETRO.md").exists()


async def test_every_intervention_is_recorded_with_a_reason(sprint):
    await sprint.drive()

    events = await sprint.store.tail_events(2000)
    required = [e for e in events if e.kind == EventKind.HUMAN_INTERVENTION_REQUIRED]
    assert required, "reaching AWAITING_MERGE must be recorded as needing a human"
    assert all(e.data.get("reason") for e in required)

    metrics = compute_metrics(events, await sprint.executions())
    assert metrics.tasks_total == 3
    assert metrics.interventions == len(required)


# ── Team Mode: does it stop where it must? ──────────────────────────────────
async def test_team_mode_escalates_a_colleagues_question_and_answers_nothing(sprint):
    await sprint.setup(mode=OperatingMode.TEAM)
    await sprint.drive()

    tx = (await sprint.by_id())["T-2"]
    sprint.host.comments[tx.published_branch] = [
        ReviewComment(id="c1", author="bob",
                      body="@carol does this break your migration?")]
    tx.state = T.IN_PR_REVIEW
    await sprint.store.upsert_task_execution(tx)

    await sprint.drive(ticks=10)

    tx = (await sprint.by_id())["T-2"]
    assert tx.state is T.NEEDS_HUMAN
    assert tx.escalation_reason is EscalationReason.NEEDS_HUMAN_TO_HUMAN
    assert "will not post this" in tx.escalation_draft

    # ...and a human resolving it puts the task back to work
    svc = EscalationService(sprint.store, sprint.bus)
    await svc.resolve(tx, note="I replied to bob; the migration is unaffected")
    assert tx.state is T.IN_PR_REVIEW
    assert "bob" in tx.human_note


async def test_team_mode_never_merges_even_when_everything_is_green(sprint):
    await sprint.setup(mode=OperatingMode.TEAM)
    await sprint.drive()

    assert sprint.host.merged == []
    for tx in await sprint.executions():
        assert tx.state is not T.DONE          # nothing finished itself


# ── Quota: does a wall pause rather than fail? ──────────────────────────────
async def test_a_quota_wall_pauses_the_sprint_instead_of_failing_it(sprint):
    from datetime import timedelta

    await sprint.store.add_quota_observation(QuotaObservation(
        provider="anthropic", reset_at=utcnow() + timedelta(hours=2), window="5h"))

    plan = await sprint.orch.tick(sprint.project)
    assert plan.paused and "quota" in plan.paused_reason
    assert await sprint.store.list_runs() == []

    sx = await sprint.sx()
    assert sx.state is X.ACTIVE                # paused dispatch, not a dead sprint

    # the window resets and the sprint simply continues
    await sprint.store.add_quota_observation(QuotaObservation(
        provider="anthropic", reset_at=utcnow() - timedelta(seconds=1), window="5h"))
    await sprint.drive()

    assert all(tx.state is T.AWAITING_MERGE for tx in await sprint.executions())


# ── Restart: does a crash lose anything? ────────────────────────────────────
async def test_a_restart_mid_sprint_resumes_on_the_same_branches(sprint):
    await sprint.scheduler.start()
    await sprint.orch.tick(sprint.project)     # dispatch, then "crash"
    await asyncio.sleep(0.05)
    await sprint.scheduler.stop()

    before = {tx.external_task_id: tx.branch for tx in await sprint.executions()}
    assert before, "nothing was dispatched, so nothing is being tested"

    # simulate the hard kill: runs left mid-flight with no supervisor behind them
    for run in await sprint.store.list_runs():
        if run.state not in (RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED):
            run.state = RunState.FAILED
            await sprint.store.update_run(run)

    await sprint.setup()                        # a fresh daemon over the same store
    assert await sprint.orch.adopt(sprint.project) >= 0
    await sprint.drive()

    after = {tx.external_task_id: tx.branch for tx in await sprint.executions()}
    for external_id, branch in before.items():
        if branch is None:
            continue          # never started before the crash; nothing to preserve
        assert after[external_id] == branch, f"{external_id} changed branch on restart"
    assert all(tx.state is T.AWAITING_MERGE for tx in await sprint.executions())
