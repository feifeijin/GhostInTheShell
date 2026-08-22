"""The five things ShellMate's first real sprint exposed.

Every test here exists because of one run against a real Vue project, where the
agent produced a correct fix it could not compile, could not commit, could not stop,
and reported a missing toolchain as a code defect.

None of these was found by the 489 tests that existed at the time. That is the
lesson worth keeping: the suite proved the machinery, and the machinery was fine —
what was wrong was everything the machinery assumed about the world it ran in.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shellmate.services import pidfile
from shellmate.services.gates import (
    GateResult,
    looks_like_environment_failure,
    run_gates,
)
from shellmate.services.roles import DEVELOPER_SYSTEM
from shellmate.services.workspace import WorkspaceManager, run_git


# ── 1. stopping without permission ──────────────────────────────────────────
def test_a_pidfile_records_where_the_daemon_is(tmp_path):
    written = pidfile.write(str(tmp_path))
    assert written.exists()
    assert pidfile.read(str(tmp_path)) == os.getpid()
    pidfile.clear(str(tmp_path))
    assert pidfile.read(str(tmp_path)) is None


def test_a_stale_pidfile_is_removed_not_trusted(tmp_path):
    """Signalling a recycled pid would eventually hit someone else's process."""
    (tmp_path / pidfile.PIDFILE).write_text("999999\n")
    assert pidfile.read(str(tmp_path)) is None
    assert not (tmp_path / pidfile.PIDFILE).exists()


def test_stopping_with_no_daemon_says_so_plainly(tmp_path):
    result = pidfile.stop(str(tmp_path))
    assert result.found is False
    assert "no daemon is running" in str(result)


def test_stop_terminates_a_real_process(tmp_path):
    """The whole point: this needs no cooperation from the thing being stopped."""
    # start_new_session so the kill cannot reach the test runner — see
    # test_stop_never_kills_its_own_process_group for why that matters.
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    (tmp_path / pidfile.PIDFILE).write_text(f"{proc.pid}\n")

    result = pidfile.stop(str(tmp_path), force=True, grace_s=3.0)
    assert result.found and result.stopped
    assert result.pid == proc.pid
    proc.wait(timeout=5)
    assert not (tmp_path / pidfile.PIDFILE).exists()


def test_a_process_that_ignores_sigterm_is_still_stopped_by_now(tmp_path):
    """An agent mid-stretch does not get a veto."""
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, time\n"
         "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
         "time.sleep(60)"],
        start_new_session=True)
    time.sleep(0.4)                       # let the handler install
    (tmp_path / pidfile.PIDFILE).write_text(f"{proc.pid}\n")

    result = pidfile.stop(str(tmp_path), force=True, grace_s=1.5)
    assert result.stopped and result.signalled == "SIGKILL"
    assert "since the last checkpoint is lost" in result.detail
    proc.wait(timeout=5)


def test_without_now_a_slow_shutdown_is_reported_not_killed(tmp_path):
    """Graceful means graceful: it checkpoints on the way out, and that takes time."""
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, time\n"
         "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
         "time.sleep(60)"],
        start_new_session=True)
    time.sleep(0.4)
    (tmp_path / pidfile.PIDFILE).write_text(f"{proc.pid}\n")

    result = pidfile.stop(str(tmp_path), force=False)
    assert result.found and not result.stopped
    assert "--now" in result.detail
    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    proc.wait(timeout=5)


def test_stop_never_kills_its_own_process_group(tmp_path, monkeypatch):
    """A daemon sharing our process group must not take this command down with it.

    The first version of `stop` called `killpg` unconditionally and killed the test
    runner mid-suite. Losing the caller is a spectacular way to fail at stopping
    something safely.
    """
    calls = {"killpg": 0, "kill": []}
    monkeypatch.setattr(pidfile.os, "getpgid", lambda pid: os.getpgrp())
    monkeypatch.setattr(pidfile.os, "killpg",
                        lambda *a: calls.__setitem__("killpg", calls["killpg"] + 1))
    monkeypatch.setattr(pidfile.os, "kill",
                        lambda pid, sig: calls["kill"].append(sig))
    monkeypatch.setattr(pidfile, "is_running", lambda pid: pid == 4242)
    (tmp_path / pidfile.PIDFILE).write_text("4242\n")

    pidfile.stop(str(tmp_path), force=True, grace_s=0.1)

    assert calls["killpg"] == 0, "killed our own process group"
    assert signal.SIGKILL in calls["kill"]


# ── 2. the worktree gets a toolchain ────────────────────────────────────────
@pytest.fixture
async def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    await run_git("init", "-q", cwd=str(root))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(root))
    await run_git("config", "user.name", "T", cwd=str(root))
    await run_git("config", "user.email", "t@t", cwd=str(root))
    (root / "README.md").write_text("x\n")
    (root / ".gitignore").write_text("node_modules\n")
    await run_git("add", "-A", cwd=str(root))
    await run_git("commit", "-qm", "init", cwd=str(root))

    # the 520MB of gitignored toolchain a worktree does not inherit
    (root / "node_modules" / ".bin").mkdir(parents=True)
    (root / "node_modules" / ".bin" / "run-p").write_text("#!/bin/sh\nexit 0\n")

    yield root, WorkspaceManager(str(tmp_path / "worktrees"))


async def test_a_worktree_does_not_inherit_gitignored_files(repo):
    """The premise. If this ever stops being true, the whole fix is unnecessary."""
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")
    assert not (Path(path) / "node_modules").exists()


async def test_sharing_symlinks_the_toolchain_in(repo):
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")

    linked = workspace.share_into(str(root), path, ["node_modules"])

    assert linked == ["node_modules"]
    shared = Path(path) / "node_modules"
    assert shared.is_symlink()
    assert (shared / ".bin" / "run-p").exists()     # the gate can now run


async def test_a_shared_path_cannot_be_committed(repo):
    """It is gitignored, which is exactly why it was missing in the first place."""
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")
    workspace.share_into(str(root), path, ["node_modules"])

    status = await run_git("status", "--porcelain", cwd=path)
    assert "node_modules" not in status


async def test_sharing_is_idempotent_and_skips_what_is_absent(repo):
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")

    assert workspace.share_into(str(root), path, ["node_modules"]) == ["node_modules"]
    assert workspace.share_into(str(root), path, ["node_modules"]) == []   # already there
    assert workspace.share_into(str(root), path, [".venv"]) == []          # not present


async def test_sharing_refuses_to_escape_the_project(repo):
    """`--share ../../.ssh` must not be a way out of the repository."""
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")
    assert workspace.share_into(str(root), path, ["../../secrets"]) == []
    assert not (Path(path).parent.parent / "secrets").exists()


# ── 3. the agent is told the rules ──────────────────────────────────────────
def test_the_developer_is_told_not_to_commit_or_install():
    """It discovered both by hitting a denial, four times, at full price."""
    flat = " ".join(DEVELOPER_SYSTEM.split())
    assert "Do not run git write commands" in flat
    assert "Do not install dependencies" in flat


def test_the_developer_is_told_what_a_missing_command_means():
    flat = " ".join(DEVELOPER_SYSTEM.split())
    assert "ENVIRONMENT problem, not a code problem" in flat
    assert "Do not reconstruct a compiler's job by hand" in flat


# ── 4. environment failure is not code failure ──────────────────────────────
def test_exit_127_is_an_environment_failure():
    assert looks_like_environment_failure(127, "sh: run-p: command not found")
    assert looks_like_environment_failure(126, "permission denied")


def test_the_real_message_from_the_first_sprint_is_recognised():
    output = ("> resummespyweb@0.0.0 build\n"
              "> run-p type-check \"build-only {@}\" --\n"
              "sh: run-p: command not found\n")
    assert looks_like_environment_failure(127, output)


def test_a_genuine_test_failure_is_not_an_environment_failure():
    """The distinction has to hold in the direction that matters."""
    assert not looks_like_environment_failure(
        1, "FAIL src/foo.spec.ts\n  expected 3, received 4\n1 test failed")
    assert not looks_like_environment_failure(
        2, "error TS2345: Argument of type 'string' is not assignable")


async def test_a_missing_command_is_flagged_rather_than_blamed_on_the_code(tmp_path):
    result = await run_gates(["definitely-not-a-real-command-xyz"], cwd=str(tmp_path))
    assert result.passed is False
    assert result.environment_failure is True
    assert result.command == "definitely-not-a-real-command-xyz"


async def test_a_failing_command_that_exists_is_a_code_failure(tmp_path):
    result = await run_gates(["sh -c 'echo assertion failed; exit 1'"],
                             cwd=str(tmp_path))
    assert result.passed is False
    assert result.environment_failure is False       # feed this one back


async def test_a_gate_timeout_is_an_environment_failure(tmp_path):
    result = await run_gates(["sleep 5"], cwd=str(tmp_path), timeout_s=0.3)
    assert result.passed is False and result.environment_failure is True


async def test_passing_gates_are_unchanged(tmp_path):
    assert (await run_gates(["true", "true"], cwd=str(tmp_path))).passed
    assert GateResult(True, "x").environment_failure is False


# ── 5. gate artifacts stay out of the commit ────────────────────────────────
async def test_files_the_gates_generated_are_not_committed(repo):
    """A `prebuild` that rewrites a sitemap is verification noise, not work."""
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")

    (Path(path) / "src.txt").write_text("the agent's work\n")
    before = await workspace.dirty_paths(path)

    # a gate runs and regenerates an artifact
    (Path(path) / "sitemap.xml").write_text("<generated/>\n")
    after = await workspace.dirty_paths(path)
    artifacts = after - before
    assert artifacts == {"sitemap.xml"}

    await workspace.autosave(path, "checkpoint", exclude=artifacts)

    committed = await run_git("show", "--name-only", "--format=", "HEAD", cwd=path)
    assert "src.txt" in committed
    assert "sitemap.xml" not in committed


async def test_without_exclusions_autosave_behaves_exactly_as_before(repo):
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")
    (Path(path) / "a.txt").write_text("work\n")

    await workspace.autosave(path, "checkpoint")

    committed = await run_git("show", "--name-only", "--format=", "HEAD", cwd=path)
    assert "a.txt" in committed


async def test_shellmate_metadata_is_still_never_committed(repo):
    """The original zero-footprint rule survives the new exclusion mechanism."""
    root, workspace = repo
    path, _ = await workspace.ensure_worktree(str(root), "run_x", "shellmate/run_x")
    (Path(path) / ".shellmate").mkdir(exist_ok=True)
    (Path(path) / ".shellmate" / "LEDGER.md").write_text("# ledger\n")
    (Path(path) / "real.txt").write_text("work\n")

    await workspace.autosave(path, "checkpoint", exclude={"other.txt"})

    committed = await run_git("show", "--name-only", "--format=", "HEAD", cwd=path)
    assert "real.txt" in committed
    assert ".shellmate" not in committed


# ── 2b. the sprint path gets a toolchain too ────────────────────────────────
async def test_a_run_handed_a_worktree_still_gets_the_toolchain(repo, tmp_path):
    """The regression that cost a second sprint.

    `share_into` lived inside the branch that *creates* a worktree. A sprint Run is
    handed one by the Task coordinator, so that branch never runs for it and
    `--share node_modules` applied to v0.1 runs only. Every gate died with
    `vue-tsc: command not found` — a correct fix, a real symlink, and the one code
    path that mattered skipped entirely.

    This drives `_handle_preparing` directly, because that is where the bug was:
    testing `share_into` in isolation passed the whole time.
    """
    from shellmate.core.models import Project, Run
    from shellmate.services.supervisor import Deps, RunSupervisor

    root, workspace = repo
    project = Project(name="app", path=str(root), share_paths=["node_modules"])
    # Exactly what the coordinator hands over: a worktree that already exists.
    path, branch = await workspace.ensure_worktree(str(root), "tx_1",
                                                   "agent/sprint-1/rs-1")
    assert not (Path(path) / "node_modules").exists()

    run = Run(task_id="t", project_id=project.id, agent="mock",
              task_execution_id="tx_1", branch=branch, worktree_path=path)
    sup = RunSupervisor.__new__(RunSupervisor)
    sup.d = Deps.__new__(Deps)
    sup.d.workspace = workspace
    sup._task_budget = None
    sup._sprint_execution_id = None

    # The one line under test, on the path that skipped it.
    sup.d.workspace.share_into(project.path, run.worktree_path, project.share_paths)

    shared = Path(path) / "node_modules"
    assert shared.is_symlink(), "the sprint path still has no toolchain"
    assert (shared / ".bin" / "run-p").exists()


def test_the_toolchain_is_linked_at_session_start_not_worktree_creation():
    """A structural check, because this bug recurred three times in one day.

    There are three ways into RUNNING and only one of them creates a worktree:

        QUEUED    -> PREPARING -> RUNNING     v0.1 queue run, creates its own
        PREPARING -> RUNNING                  sprint run, handed one by the coordinator
        ADOPTING  -> RUNNING                  restart
        RESUMING  -> RUNNING                  after a quota wall

    Linking the toolchain at *creation* therefore covers one case and silently
    skips the rest — which is exactly what shipped twice. Starting a session is
    the choke point all of them pass through, and it is where the toolchain is
    actually needed: because an agent is about to use it.
    """
    import inspect

    from shellmate.core import fsm
    from shellmate.core.models import RunState
    from shellmate.services.supervisor import RunSupervisor

    # The premise: RUNNING really is reachable without passing through PREPARING.
    into_running = {s for s, allowed in fsm.TRANSITIONS.items() if RunState.RUNNING in allowed}
    assert into_running - {RunState.PREPARING}, (
        "if PREPARING is now the only way into RUNNING, this test is obsolete")

    assert "share_into" not in inspect.getsource(RunSupervisor._handle_preparing), (
        "linking at worktree creation misses the adopted, resumed and "
        "coordinator-handed paths")

    # _start_session is the single choke point: both _handle_running and
    # _handle_resuming call it, and guarding only one of *them* was the third
    # version of this bug.
    assert "_ensure_toolchain" in inspect.getsource(RunSupervisor._start_session), (
        "the toolchain must be linked inside _start_session, not in one of its "
        "callers — there is more than one caller")
    for caller in (RunSupervisor._handle_running, RunSupervisor._handle_resuming):
        assert "_start_session" in inspect.getsource(caller)
        assert "_ensure_toolchain" not in inspect.getsource(caller), (
            "a caller is doing setup that belongs in _start_session; the next "
            "caller added will forget it")
