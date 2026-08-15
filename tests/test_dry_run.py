"""Stage 0: showing what would happen, for zero tokens.

The load-bearing test is `test_planning_writes_absolutely_nothing`. A dry run that
quietly created an execution row would be worse than no dry run at all: you would
inspect a plan and, in doing so, change the thing you were inspecting. It compares
the database byte for byte.

Everything else here is about the plan being *true* — the same priority order, the
same concurrency cap, the same quota block and the same prompts the real tick would
use. A dry run that disagrees with the tick is a lie with a friendly interface.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

import pytest

from shellmate.adapters.scrum.file import FileScrumProvider
from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import utcnow
from shellmate.core.models import (
    EscalationReason,
    Project,
    QuotaObservation,
    SprintExecution,
    TaskExecution,
    TaskExecutionState,
)
from shellmate.services.dry_run import plan_sprint, render

T = TaskExecutionState

SPRINT_YAML = """
sprint:
  id: "2026-w32"
  name: "Sprint 32"
  goal: "Ship the thing"
  state: active
tasks:
  - id: "RS-1"
    title: "Fix the refresh bug"
    description: "A long enough description that it does not trip the thin-description warning, describing the bug in real detail."
    acceptance_criteria: "The list refreshes without a manual reload"
    priority: 10
    state: ready
  - id: "RS-2"
    title: "Write the tools page"
    description: "Another description with enough substance in it to avoid the warning about thin task descriptions."
    acceptance_criteria: "The page has real content"
    priority: 20
    state: ready
"""


def write_sprint(repo: Path, text: str = SPRINT_YAML) -> None:
    (repo / ".shellmate").mkdir(parents=True, exist_ok=True)
    (repo / ".shellmate" / "sprint.yaml").write_text(text)


def digest(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
async def env(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    write_sprint(repo)

    db = str(tmp_path / "d.db")
    store = SqliteStore(db)
    await store.connect()
    await store.migrate()
    project = Project(name="app", path=str(repo), gates=["npm test"])
    await store.upsert_project(project)

    yield store, project, FileScrumProvider(), repo, db
    await store.close()


# ── the guarantee ───────────────────────────────────────────────────────────
async def test_planning_writes_absolutely_nothing(env):
    """Byte-for-byte. Inspecting a plan must not change what it plans."""
    store, project, provider, _, db = env
    before = digest(db)

    await plan_sprint(store, provider, project)
    await plan_sprint(store, provider, project)

    assert digest(db) == before
    assert await store.list_sprint_executions() == []
    assert await store.list_task_executions() == []
    assert await store.list_runs() == []
    assert await store.list_tasks() == []


async def test_planning_creates_no_worktree_and_no_branch(env, tmp_path):
    """It derives the branch *name* without asking git for anything."""
    store, project, provider, repo, _ = env
    plan = await plan_sprint(store, provider, project)

    assert plan.would_start[0].branch == "agent/sprint-32/rs-1-fix-the-refresh-bug"
    assert not (tmp_path / "worktrees").exists()
    assert not (repo / ".git").exists()          # the fixture repo is not even a repo


# ── the plan matches the tick ───────────────────────────────────────────────
async def test_it_dispatches_in_the_humans_priority_order(env):
    store, project, provider, _, _ = env
    plan = await plan_sprint(store, provider, project)
    assert [r.task.id for r in plan.would_start] == ["RS-1", "RS-2"]


async def test_the_concurrency_cap_is_respected_and_the_rest_is_held_back(env):
    store, project, provider, _, _ = env
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="2026-w32", max_concurrent_tasks=1)
    await store.upsert_sprint_execution(sx)

    plan = await plan_sprint(store, provider, project)
    assert [r.task.id for r in plan.would_start] == ["RS-1"]
    assert [t.id for t, _ in plan.held_back] == ["RS-2"]
    assert "no free slot" in plan.held_back[0][1]


async def test_a_spent_quota_window_shows_as_paused_rather_than_as_work(env):
    store, project, provider, _, _ = env
    await store.add_quota_observation(QuotaObservation(
        provider="anthropic", reset_at=utcnow() + timedelta(hours=2), window="5h"))

    plan = await plan_sprint(store, provider, project)
    assert "quota" in plan.paused_reason
    assert plan.would_start == []
    assert "DISPATCH PAUSED" in render(plan, show_prompts=False)


async def test_work_already_in_flight_is_counted_not_re_dispatched(env):
    store, project, provider, _, _ = env
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="2026-w32")
    await store.upsert_sprint_execution(sx)
    await store.upsert_task_execution(TaskExecution(
        sprint_execution_id=sx.id, project_id=project.id, provider="file",
        external_task_id="RS-1", state=T.IN_PROGRESS, branch="agent/x"))

    plan = await plan_sprint(store, provider, project)
    assert plan.in_flight == 1
    assert [r.task.id for r in plan.would_start] == ["RS-2"]


async def test_tasks_already_waiting_on_you_are_surfaced(env):
    store, project, provider, _, _ = env
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="2026-w32")
    await store.upsert_sprint_execution(sx)
    await store.upsert_task_execution(TaskExecution(
        sprint_execution_id=sx.id, project_id=project.id, provider="file",
        external_task_id="RS-1", state=T.NEEDS_HUMAN,
        escalation_reason=EscalationReason.AMBIGUOUS_REQUIREMENT,
        escalation_detail="what does 'fast' mean?"))

    plan = await plan_sprint(store, provider, project)
    assert plan.waiting_on_you == [("RS-1", "what does 'fast' mean?")]
    assert "Already waiting on you" in render(plan, show_prompts=False)


async def test_a_task_removed_from_the_tracker_shows_as_drift(env):
    store, project, provider, repo, _ = env
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="2026-w32")
    await store.upsert_sprint_execution(sx)
    await store.upsert_task_execution(TaskExecution(
        sprint_execution_id=sx.id, project_id=project.id, provider="file",
        external_task_id="RS-9", state=T.IN_PROGRESS, branch="agent/gone"))

    plan = await plan_sprint(store, provider, project)
    assert plan.drift and "RS-9" in plan.drift[0]
    assert "would escalate to you" in plan.drift[0]


# ── the prompts ─────────────────────────────────────────────────────────────
async def test_it_shows_the_exact_developer_prompt(env):
    store, project, provider, _, _ = env
    plan = await plan_sprint(store, provider, project)

    prompt = plan.would_start[0].prompt
    assert "# Task RS-1: Fix the refresh bug" in prompt
    assert "## Acceptance criteria" in prompt
    assert "The list refreshes without a manual reload" in prompt


async def test_the_rendered_output_includes_both_prompts(env):
    store, project, provider, _, _ = env
    text = render(await plan_sprint(store, provider, project), show_prompts=True)
    assert "DEVELOPER PROMPT — RS-1" in text
    assert "REVIEWER PROMPT — RS-1" in text
    assert "no tokens" in text


async def test_prompts_can_be_suppressed_and_a_single_task_selected(env):
    store, project, provider, _, _ = env
    quiet = render(await plan_sprint(store, provider, project,
                                     include_prompts=False), show_prompts=False)
    assert "DEVELOPER PROMPT" not in quiet

    one = await plan_sprint(store, provider, project, only_task="RS-2")
    assert [r.task.id for r in one.would_start] == ["RS-2"]


# ── honesty about cost ──────────────────────────────────────────────────────
async def test_it_reports_a_session_floor_and_refuses_to_guess_tokens(env):
    """Sessions are countable. Tokens are not, and a made-up number would be
    trusted precisely because it looks precise."""
    store, project, provider, _, _ = env
    plan = await plan_sprint(store, provider, project)
    assert plan.sessions_remaining == 4          # 2 tasks x (developer + reviewer)

    text = render(plan, show_prompts=False)
    assert "at least 4 agent session(s)" in text
    assert "not guessed here" in text


# ── advisory warnings ───────────────────────────────────────────────────────
async def test_it_warns_when_the_reviewer_would_have_nothing_to_judge(env, tmp_path):
    store, project, provider, repo, _ = env
    write_sprint(repo, SPRINT_YAML.replace(
        '    acceptance_criteria: "The list refreshes without a manual reload"\n', ""))

    plan = await plan_sprint(store, provider, project)
    assert any("no acceptance criteria on RS-1" in w for w in plan.warnings)
    assert plan.would_start                      # advisory, never blocking


async def test_it_warns_about_a_project_with_no_gates(env):
    store, project, provider, _, _ = env
    project.gates = []
    plan = await plan_sprint(store, provider, project)
    assert any("no gates configured" in w for w in plan.warnings)


async def test_no_sprint_is_reported_plainly_rather_than_as_an_error(env, tmp_path):
    store, project, provider, repo, _ = env
    (repo / ".shellmate" / "sprint.yaml").unlink()

    plan = await plan_sprint(store, provider, project)
    assert plan.sprint is None
    assert plan.would_start == []
    assert "no active sprint" in render(plan)


async def test_the_plan_reflects_the_config_not_a_stale_stored_value(env):
    """The tick applies `[scrum] max_concurrent_tasks` before dispatching, so a plan
    showing the old value would describe a sprint nobody is about to run."""
    store, project, provider, _, _ = env
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="2026-w32", max_concurrent_tasks=2)
    await store.upsert_sprint_execution(sx)

    plan = await plan_sprint(store, provider, project, max_concurrent_tasks=1)

    assert plan.max_concurrent == 1
    assert [r.task.id for r in plan.would_start] == ["RS-1"]
    assert [t.id for t, _ in plan.held_back] == ["RS-2"]


async def test_without_config_the_plan_uses_what_is_stored(env):
    store, project, provider, _, _ = env
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="2026-w32", max_concurrent_tasks=1)
    await store.upsert_sprint_execution(sx)

    assert (await plan_sprint(store, provider, project)).max_concurrent == 1


async def test_the_plan_shows_the_ceiling_each_task_would_run_under(env):
    """A plan is the last moment to notice an unset ceiling before an overnight
    run rather than after one."""
    store, project, provider, _, _ = env
    plan = await plan_sprint(store, provider, project,
                             budget="task 400,000 tok · run unlimited")
    text = render(plan, show_prompts=False)
    assert "budget  task 400,000 tok" in text
