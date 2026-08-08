"""Phase B: worktree ownership moves from Run to Task execution (ADR-0003).

The v0.1 rule was one Run = one branch. Scrum needs one *Task* = one branch = one PR
across many Runs. These tests pin the new behaviour and, just as importantly, prove
the v0.1 path is unchanged.
"""

from __future__ import annotations

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import (
    AgentRole,
    Project,
    Run,
    RunState,
    SprintExecution,
    Task,
    TaskExecution,
)
from shellmate.core.scrum import TaskRef
from shellmate.services.task_workspace import TaskWorkspace, task_branch_name
from shellmate.services.workspace import GitError, WorkspaceManager, run_git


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

    store = SqliteStore(str(tmp_path / "b.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(repo))
    await store.upsert_project(project)
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1", sprint_name="Sprint 31")
    await store.upsert_sprint_execution(sx)
    # runs.task_id is a real foreign key; Scrum runs still hang off a v0.1 Task row
    # until Phase F stops creating them. One shared row is enough for these tests.
    task = Task(project_id=project.id, title="carrier", prompt="x")
    await store.add_task(task)
    workspace = WorkspaceManager(str(tmp_path / "worktrees"))
    yield store, project, sx, workspace, TaskWorkspace(store, workspace), str(repo), task
    await store.close()


def _write(worktree: str, name: str, text: str) -> None:
    """Sync helper — keeps blocking file I/O out of the async test bodies."""
    from pathlib import Path
    Path(worktree, name).write_text(text)


async def make_tx(store, project, sx, external_id="T-1", title="Add caching"):
    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                       provider="file", external_task_id=external_id, title=title)
    await store.upsert_task_execution(tx)
    return tx


# ── branch naming ───────────────────────────────────────────────────────────
def test_branch_name_is_readable_and_traceable():
    task = TaskRef(id="T-42", sprint_id="s", title="Add rate limiting to the scraper")
    name = task_branch_name("Sprint 31", task)
    assert name == "agent/sprint-31/t-42-add-rate-limiting-to-the-scraper"
    assert name.startswith("agent/")          # not shellmate/run_...
    assert "t-42" in name                     # traceable back to the tracker


def test_branch_name_survives_hostile_titles():
    for title in ("", "   ", "!!!", "日本語のタイトル"):
        name = task_branch_name("S", TaskRef(id="T-1", sprint_id="s", title=title))
        assert name.startswith("agent/s/")
        assert " " not in name and name == name.strip("/")


# ── one Task, one branch, many Runs ─────────────────────────────────────────
async def test_three_runs_on_one_task_share_one_branch(env):
    """The headline of Phase B: developer, reviewer and fix runs all commit to one
    branch so the Task produces exactly one PR."""
    store, project, sx, workspace, tw, repo, task_row = env
    tx = await make_tx(store, project, sx)
    task = TaskRef(id="T-1", sprint_id="s1", title="Add caching")

    for _ in range(3):
        tx = await tw.ensure(tx, project, sx.sprint_name, task)

    # for-each-ref avoids git's '*'/'+' checkout markers in `branch --list` output
    branches = (await run_git("for-each-ref", "--format=%(refname:short)",
                              "refs/heads/agent", cwd=repo)).split()
    assert len(branches) == 1, f"expected exactly one branch, got {branches}"
    assert tx.branch == task_branch_name(sx.sprint_name, task)

    saved = await store.find_task_execution(sx.id, "T-1")
    assert saved.worktree_path == tx.worktree_path and saved.branch == tx.branch


async def test_two_tasks_never_share_a_worktree(env):
    store, project, sx, workspace, tw, repo, task_row = env
    t1 = await tw.ensure(await make_tx(store, project, sx, "T-1", "first"), project,
                         sx.sprint_name, TaskRef(id="T-1", sprint_id="s1", title="first"))
    t2 = await tw.ensure(await make_tx(store, project, sx, "T-2", "second"), project,
                         sx.sprint_name, TaskRef(id="T-2", sprint_id="s1", title="second"))
    assert t1.worktree_path != t2.worktree_path
    assert t1.branch != t2.branch


async def test_work_accumulates_across_runs_on_the_same_branch(env):
    """Subtask 1's commit must still be there when subtask 2 runs."""
    store, project, sx, workspace, tw, repo, task_row = env
    tx = await make_tx(store, project, sx)
    task = TaskRef(id="T-1", sprint_id="s1", title="Add caching")
    tx = await tw.ensure(tx, project, sx.sprint_name, task)

    _write(tx.worktree_path, "one.txt", "subtask 1\n")
    await workspace.autosave(tx.worktree_path, "shellmate: checkpoint (subtask 1)")

    tx = await tw.ensure(tx, project, sx.sprint_name, task)      # next run
    _write(tx.worktree_path, "two.txt", "subtask 2\n")
    await workspace.autosave(tx.worktree_path, "shellmate: checkpoint (subtask 2)")

    tracked = await run_git("ls-tree", "-r", "--name-only", "HEAD",
                            cwd=tx.worktree_path)
    assert "one.txt" in tracked and "two.txt" in tracked
    assert ".shellmate" not in tracked        # zero footprint still holds


async def test_ensure_adopts_an_existing_worktree_after_restart(env):
    """A daemon restart must reattach, not recreate."""
    store, project, sx, workspace, tw, repo, task_row = env
    tx = await make_tx(store, project, sx)
    task = TaskRef(id="T-1", sprint_id="s1", title="Add caching")
    tx = await tw.ensure(tx, project, sx.sprint_name, task)
    first_path = tx.worktree_path

    # a "restart": fresh objects, same store
    reloaded = await store.find_task_execution(sx.id, "T-1")
    fresh_tw = TaskWorkspace(store, WorkspaceManager(workspace.worktrees_dir))
    reloaded = await fresh_tw.ensure(reloaded, project, sx.sprint_name, task)
    assert reloaded.worktree_path == first_path


async def test_worktree_moved_off_its_branch_is_reported_not_silently_fixed(env):
    """Switching branches under us would mix or discard work — fail loudly."""
    store, project, sx, workspace, tw, repo, task_row = env
    tx = await tw.ensure(await make_tx(store, project, sx), project, sx.sprint_name,
                         TaskRef(id="T-1", sprint_id="s1", title="Add caching"))
    await run_git("checkout", "-q", "-b", "someone-elses-branch", cwd=tx.worktree_path)
    with pytest.raises(GitError, match="expected"):
        await workspace.ensure_worktree(project.path, tx.id, tx.branch)


# ── concurrency guard ───────────────────────────────────────────────────────
async def test_one_active_run_per_task_but_many_tasks_in_parallel(env):
    store, project, sx, workspace, tw, repo, task_row = env
    tx1 = await make_tx(store, project, sx, "T-1")
    tx2 = await make_tx(store, project, sx, "T-2")

    ok, _ = await tw.can_start_run(tx1)
    assert ok is True

    active = Run(task_id=task_row.id, project_id=project.id, agent="mock",
                 task_execution_id=tx1.id, state=RunState.RUNNING)
    await store.add_run(active)

    ok, why = await tw.can_start_run(tx1)
    assert ok is False and "already has an active run" in why
    ok2, _ = await tw.can_start_run(tx2)          # a different task is unaffected
    assert ok2 is True


async def test_finished_run_releases_the_task(env):
    store, project, sx, workspace, tw, repo, task_row = env
    tx = await make_tx(store, project, sx)
    run = Run(task_id=task_row.id, project_id=project.id, agent="mock",
              task_execution_id=tx.id, state=RunState.RUNNING)
    await store.add_run(run)
    assert (await tw.can_start_run(tx))[0] is False

    run.state = RunState.COMPLETED
    await store.update_run(run)
    assert (await tw.can_start_run(tx))[0] is True


async def test_waiting_runs_still_hold_the_task_worktree(env):
    """A run parked on quota still owns the tree — starting a second would corrupt it.
    (Contrast with TASK_WAIT_STATES, which is about *sprint* concurrency.)"""
    store, project, sx, workspace, tw, repo, task_row = env
    tx = await make_tx(store, project, sx)
    run = Run(task_id=task_row.id, project_id=project.id, agent="mock",
              task_execution_id=tx.id, state=RunState.WAITING_QUOTA)
    await store.add_run(run)
    assert (await tw.can_start_run(tx))[0] is False


# ── Run model carries its Scrum position ────────────────────────────────────
async def test_run_persists_role_and_task_linkage(env):
    store, project, sx, workspace, tw, repo, task_row = env
    tx = await make_tx(store, project, sx)
    run = Run(task_id=task_row.id, project_id=project.id, agent="mock",
              task_execution_id=tx.id, external_subtask_id="T-1.2",
              review_cycle_id="rev_1", role=AgentRole.REVIEWER)
    await store.add_run(run)
    back = await store.get_run(run.id)
    assert back.role is AgentRole.REVIEWER
    assert back.task_execution_id == tx.id
    assert back.external_subtask_id == "T-1.2" and back.review_cycle_id == "rev_1"


async def test_v01_runs_default_to_developer_with_no_task_linkage(env):
    """The v0.1 path must be completely unaffected."""
    store, project, sx, workspace, tw, repo, task_row = env
    run = Run(task_id=task_row.id, project_id=project.id, agent="mock")
    await store.add_run(run)
    back = await store.get_run(run.id)
    assert back.role is AgentRole.DEVELOPER
    assert back.task_execution_id is None


async def test_v01_create_worktree_still_works_and_is_idempotent(env):
    """`create_worktree` is now a thin wrapper — prove the old contract holds."""
    store, project, sx, workspace, tw, repo, task_row = env
    path1, branch1 = await workspace.create_worktree(project.path, "run_legacy")
    path2, branch2 = await workspace.create_worktree(project.path, "run_legacy")
    assert (path1, branch1) == (path2, branch2)
    assert branch1 == "shellmate/run_legacy"
