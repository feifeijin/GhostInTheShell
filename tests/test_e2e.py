"""End-to-end: the whole daemon, the whole quota cycle, and a restart.

These are the v0.1 definition-of-done tests (PLAN.md 8.1 / 8.2), compressed from
8 unattended hours to a few seconds by the mock agent's clock.
"""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from shellmate.core.events import EventKind
from shellmate.core.models import Project, RunState, Task, TaskState
from shellmate.daemon import Daemon
from shellmate.services.config import Config


def make_repo(path) -> str:
    path.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
    (path / "README.md").write_text("demo\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return str(path)


def fast_config(tmp_path) -> Config:
    return Config(data_dir=str(tmp_path / "data"), max_concurrent=2, tick_s=0.03,
                  poll_interval_s=0.03, event_wait_timeout_s=0.5,
                  periodic_checkpoint_s=999, gate_timeout_s=30,
                  resume_jitter_s=(0.0, 0.05))


async def seed(daemon: Daemon, repo: str, scenario: list) -> Task:
    project = Project(name="demo", path=repo, default_agent="mock")
    await daemon.store.upsert_project(project)
    task = Task(project_id=project.id, title="e2e task",
                prompt=json.dumps({"scenario": scenario}))
    await daemon.store.add_task(task)
    return task


async def wait_for(store, predicate, timeout=15.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        value = await predicate(store)
        if value:
            return value
        await asyncio.sleep(0.03)
    raise AssertionError("condition never became true")


async def test_e2e_quota_cycle_through_the_daemon(tmp_path):
    """Submit → dispatch → quota wall → checkpoint → wait → auto-resume → gates → done."""
    repo = make_repo(tmp_path / "proj")
    cfg = fast_config(tmp_path)
    daemon = Daemon(cfg)
    daemon_task = asyncio.create_task(daemon.run())
    try:
        await asyncio.wait_for(daemon.started.wait(), 5)
        task = await seed(daemon, repo, [
            {"output": "night shift, part one"},
            {"usage": {"tokens_in": 500, "tokens_out": 900, "cost_usd": 0.12}},
            {"limit": {"reset_in": 0.4, "window": "5h"}},
            {"output": "quota back, part two"},
            {"usage": {"cost_usd": 0.05}},
            {"done": "feature shipped"},
        ])

        done = await wait_for(daemon.store, lambda s: _task_done(s, task.id))
        assert done.state is TaskState.COMPLETED

        # The run is the unit of work; the task is the rollup. Ordering is asserted
        # here because a completed task pointing at an unfinished run would be a
        # crash-inconsistent pair.
        runs = await daemon.store.list_runs(task_id=task.id)
        assert len(runs) == 1
        run = runs[0]
        assert run.state is RunState.COMPLETED
        assert run.usage.cost_usd == pytest.approx(0.17)

        # the run crossed the quota wall
        events = await daemon.store.tail_events(300, run_id=run.id)
        states = [e.data.get("to") for e in events if e.kind == EventKind.RUN_STATE]
        assert "WAITING_QUOTA" in states and "RESUMING" in states
        assert states[-1] == "COMPLETED"
        kinds = {e.kind for e in events}
        assert EventKind.CHECKPOINT_SAVED in kinds
        assert EventKind.QUOTA_OBSERVED in kinds
        assert EventKind.NOTIFICATION_SENT in kinds

        # reviewable branch exists in the project repo with the ledger committed
        branches = subprocess.run(  # noqa: ASYNC221 - test assertion, loop contention irrelevant
            ["git", "branch", "--list", f"shellmate/{run.id}"],
            cwd=repo, capture_output=True, text=True).stdout
        assert f"shellmate/{run.id}" in branches
        # the branch carries the project's work only — no ShellMate bookkeeping
        tracked = subprocess.run(  # noqa: ASYNC221
            ["git", "ls-tree", "-r", "--name-only", f"shellmate/{run.id}"],
            cwd=repo, capture_output=True, text=True).stdout
        assert ".shellmate" not in tracked
        # the ledger survives in the store instead
        ckpt = await daemon.store.latest_checkpoint(run.id)
        assert "Task Ledger" in ckpt.ledger and "checkpoint (quota)" in ckpt.ledger
    finally:
        daemon.request_stop()
        await asyncio.wait_for(daemon_task, timeout=10)


def _task_done(store, task_id):
    async def go():
        t = await store.get_task(task_id)
        return t if t and t.state in (TaskState.COMPLETED, TaskState.FAILED,
                                      TaskState.CANCELLED) else None
    return go()


async def test_e2e_daemon_restart_adopts_and_finishes(tmp_path):
    """Daemon stops mid-quota-wait; a fresh daemon adopts the run and finishes it."""
    repo = make_repo(tmp_path / "proj")
    cfg = fast_config(tmp_path)

    daemon1 = Daemon(cfg)
    d1 = asyncio.create_task(daemon1.run())
    await asyncio.wait_for(daemon1.started.wait(), 5)
    task = await seed(daemon1, repo, [
        {"output": "before the wall"},
        {"limit": {"reset_in": 0.4}},
        {"output": "after adoption"},
        {"done": "survived a restart"},
    ])

    async def waiting(store):
        runs = await store.list_runs(task_id=task.id)
        return runs[0] if runs and runs[0].state is RunState.WAITING_QUOTA else None

    await wait_for(daemon1.store, waiting)
    daemon1.request_stop()  # systemd restart: graceful stop, checkpoint, state preserved
    await asyncio.wait_for(d1, timeout=10)

    daemon2 = Daemon(cfg)
    d2 = asyncio.create_task(daemon2.run())
    try:
        await asyncio.wait_for(daemon2.started.wait(), 5)

        async def finished(store):
            t = await store.get_task(task.id)
            return t if t.state is TaskState.COMPLETED else None

        assert await wait_for(daemon2.store, finished)
        runs = await daemon2.store.list_runs(task_id=task.id)
        events = await daemon2.store.tail_events(300, run_id=runs[0].id)
        states = [e.data.get("to") for e in events if e.kind == EventKind.RUN_STATE]
        assert "ADOPTING" in states
        reasons = [e.data.get("reason") for e in events
                   if e.kind == EventKind.CHECKPOINT_SAVED]
        assert "shutdown" in reasons or "quota" in reasons
    finally:
        daemon2.request_stop()
        await asyncio.wait_for(d2, timeout=10)
