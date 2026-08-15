"""Throwing away a test run without throwing away anything else.

Every test here is really the same test asked from a different angle: *does reset
delete only what ShellMate made?* A cleanup tool that overreaches once is a cleanup
tool nobody runs again, and the blast radius is somebody's unmerged work.

The two guarantees that matter most:

- `test_planning_changes_nothing` — the default is a dry run, and it must really be
  one. If planning deleted a worktree, "let me see what this would do" would be a
  trap rather than an answer.
- `test_a_branch_shellmate_did_not_create_is_left_alone` — the deletion list comes
  from the database, not from a name pattern. `agent/sprint-32/rs-1` looks exactly
  like ShellMate's work whether ShellMate made it or a person did.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import Project, Run, SprintExecution, Task, TaskExecution
from shellmate.services import pidfile, reset
from shellmate.services.workspace import WorkspaceManager, run_git


def _exists(*parts) -> bool:
    """Sync helpers keep blocking filesystem calls out of the async test bodies."""
    return Path(*[str(p) for p in parts]).exists()


def _read(path) -> str:
    return Path(path).read_text()


def _real(path: str) -> str:
    return os.path.realpath(path)


def _write_pid(data_dir: str, pid: int) -> None:
    Path(data_dir, pidfile.PIDFILE).write_text(f"{pid}\n")


@pytest.fixture
async def env(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    await run_git("init", "-q", cwd=str(repo))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(repo))
    await run_git("config", "user.name", "T", cwd=str(repo))
    await run_git("config", "user.email", "t@t", cwd=str(repo))
    (repo / "README.md").write_text("x\n")
    (repo / ".shellmate").mkdir()
    (repo / ".shellmate" / "sprint.yaml").write_text("sprint:\n  id: s1\n")
    await run_git("add", "-A", cwd=str(repo))
    await run_git("commit", "-qm", "init", cwd=str(repo))

    data = tmp_path / "data"
    data.mkdir()
    store = SqliteStore(str(data / "shellmate.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="app", path=str(repo))
    await store.upsert_project(project)

    yield store, project, str(data), repo, WorkspaceManager(str(tmp_path / "wt"))
    await store.close()


async def a_task(store, project) -> Task:
    task = Task(project_id=project.id, title="t", prompt="p")
    await store.add_task(task)
    return task


async def a_run_with_a_worktree(store, project, workspace, name="run_a") -> Run:
    path, branch = await workspace.ensure_worktree(project.path, name,
                                                   f"shellmate/{name}")
    task = await a_task(store, project)
    run = Run(task_id=task.id, project_id=project.id, agent="mock",
              branch=branch, worktree_path=path)
    await store.add_run(run)
    return run


# ── the dry run is really dry ───────────────────────────────────────────────
async def test_planning_changes_nothing(env):
    store, project, data, repo, workspace = env
    run = await a_run_with_a_worktree(store, project, workspace)

    plan = await reset.plan(store, data)

    assert plan.worktrees == [run.worktree_path]
    assert _exists(run.worktree_path), "planning deleted a worktree"
    assert _exists(data, "shellmate.db")
    branches = await run_git("branch", cwd=str(repo))
    assert run.branch in branches


async def test_an_empty_install_says_so_rather_than_pretending(env):
    store, _, data, _, _ = env
    assert "nothing to reset" in reset.render(await reset.plan(store, data))


# ── it refuses while the daemon is alive ────────────────────────────────────
async def test_it_will_not_run_under_a_live_daemon(env):
    """Deleting the worktree from under a running agent is not a clean slate."""
    store, project, data, _, workspace = env
    await a_run_with_a_worktree(store, project, workspace)
    pidfile.write(data)                       # this test process is the "daemon"
    try:
        plan = await reset.plan(store, data)
        assert "daemon is running" in plan.blocked
        assert "shellmate stop" in plan.blocked
        assert await reset.apply(plan, data) == [f"refused: {plan.blocked}"]
        assert _exists(data, "shellmate.db")
    finally:
        pidfile.clear(data)


async def test_a_stale_pidfile_does_not_block_forever(env):
    """A crashed daemon must not leave reset permanently refusing."""
    store, _, data, _, _ = env
    _write_pid(data, 999999)
    assert await reset.plan(store, data) is not None
    assert not (await reset.plan(store, data)).blocked


# ── only what ShellMate made ────────────────────────────────────────────────
async def test_a_branch_shellmate_did_not_create_is_left_alone(env):
    """The whole safety argument. Names are not evidence of authorship."""
    store, project, data, repo, workspace = env
    await run_git("branch", "agent/sprint-32/rs-1-looks-like-ours", cwd=str(repo))
    await a_run_with_a_worktree(store, project, workspace)

    plan = await reset.plan(store, data)
    await reset.apply(plan, data)

    assert "agent/sprint-32/rs-1-looks-like-ours" in await run_git(
        "branch", cwd=str(repo))


async def test_the_sprint_definition_survives(env):
    """.shellmate/sprint.yaml is your sprint, not an execution of it."""
    store, project, data, repo, workspace = env
    await a_run_with_a_worktree(store, project, workspace)

    await reset.apply(await reset.plan(store, data), data)

    assert _read(repo / ".shellmate" / "sprint.yaml") == "sprint:\n  id: s1\n"
    assert _exists(repo / "README.md")


async def test_a_published_branch_is_kept_and_explained(env):
    """Someone may be reviewing it. Print the command; do not press the button."""
    store, project, data, repo, workspace = env
    run = await a_run_with_a_worktree(store, project, workspace)
    run.published_branch = run.branch
    await store.update_run(run)

    plan = await reset.plan(store, data)
    assert plan.branches == []
    assert plan.published == [(project.path, run.branch)]

    lines = await reset.apply(plan, data)
    assert any("push origin --delete" in line for line in lines)
    assert run.branch in await run_git("branch", cwd=str(repo))


# ── it actually cleans up ───────────────────────────────────────────────────
async def test_apply_removes_the_worktree_the_branch_and_the_database(env):
    store, project, data, repo, workspace = env
    run = await a_run_with_a_worktree(store, project, workspace)

    lines = await reset.apply(await reset.plan(store, data), data)
    await store.close()                       # the CLI closes before deleting

    assert not _exists(run.worktree_path)
    assert run.branch not in await run_git("branch", cwd=str(repo))
    assert not _exists(data, "shellmate.db")
    assert any("removed worktree" in line for line in lines)


async def test_a_worktree_already_gone_does_not_stop_the_rest(env):
    """Reset exists partly to recover from runs that ended badly. It must not
    need a tidy starting state to do its job."""
    store, project, data, repo, workspace = env
    run = await a_run_with_a_worktree(store, project, workspace)
    import shutil
    shutil.rmtree(run.worktree_path)

    plan = await reset.plan(store, data)
    assert plan.worktrees == []               # not on disk, nothing to remove
    lines = await reset.apply(plan, data)
    assert run.branch not in await run_git("branch", cwd=str(repo))
    assert any("cleared" in line for line in lines)


async def test_sprint_task_branches_are_collected_too(env):
    """A sprint Task owns its branch; the Run only borrows it."""
    store, project, data, repo, workspace = env
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1")
    await store.upsert_sprint_execution(sx)
    path, branch = await workspace.ensure_worktree(project.path, "tx_1",
                                                  "agent/sprint-1/rs-1")
    await store.upsert_task_execution(TaskExecution(
        sprint_execution_id=sx.id, project_id=project.id, provider="file",
        external_task_id="RS-1", branch=branch, worktree_path=path))

    plan = await reset.plan(store, data)
    assert (project.path, branch) in plan.branches
    assert plan.task_executions == 1

    await reset.apply(plan, data)
    assert branch not in await run_git("branch", cwd=str(repo))


async def test_a_branch_is_only_listed_once(env):
    """A Task and its Runs share one branch; deleting it twice reports an error
    that reads like a failure when nothing failed."""
    store, project, data, repo, workspace = env
    path, branch = await workspace.ensure_worktree(project.path, "tx_1",
                                                  "agent/sprint-1/rs-1")
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1")
    await store.upsert_sprint_execution(sx)
    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                       provider="file", external_task_id="RS-1",
                       branch=branch, worktree_path=path)
    await store.upsert_task_execution(tx)
    task = await a_task(store, project)
    await store.add_run(Run(task_id=task.id, project_id=project.id, agent="mock",
                            branch=branch, worktree_path=path,
                            task_execution_id=tx.id))

    plan = await reset.plan(store, data)
    assert [b for _, b in plan.branches].count(branch) == 1


def test_the_rendered_plan_names_what_it_will_not_touch():
    plan = reset.ResetPlan(branches=[("/repo", "agent/x")], runs=1)
    text = reset.render(plan)
    assert "sprint.yaml" in text
    assert "--yes" in text


async def test_the_worktree_finds_its_way_home(env):
    """_repo_for reads the worktree's .git pointer; without it we would not know
    which repository to run `worktree remove` in."""
    store, project, data, _, workspace = env
    path, _ = await workspace.ensure_worktree(project.path, "run_a", "shellmate/run_a")
    assert reset._repo_for(path) == _real(project.path)
