from __future__ import annotations

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import Project, Run, Task
from shellmate.services.bus import EventBus
from shellmate.services.checkpoint import Checkpointer
from shellmate.services.ledger import Ledger, continue_prompt, resume_prompt
from shellmate.services.workspace import GitError, WorkspaceManager, run_git


@pytest.fixture
async def project_repo(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    await run_git("init", "-q", cwd=str(repo))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(repo))
    await run_git("config", "user.name", "Test", cwd=str(repo))
    await run_git("config", "user.email", "t@t", cwd=str(repo))
    (repo / "README.md").write_text("hello\n")
    await run_git("add", "-A", cwd=str(repo))
    await run_git("commit", "-qm", "init", cwd=str(repo))
    return str(repo)


@pytest.fixture
def workspace(tmp_path):
    return WorkspaceManager(str(tmp_path / "worktrees"))


@pytest.fixture
async def store(tmp_path):
    s = SqliteStore(str(tmp_path / "sm.db"))
    await s.connect()
    await s.migrate()
    yield s
    await s.close()


async def test_validate_rejects_non_repo(workspace, tmp_path):
    bare = tmp_path / "notrepo"
    bare.mkdir()
    with pytest.raises(GitError):
        await workspace.validate_project(str(bare))


async def test_worktree_per_run_with_branch_and_base(workspace, project_repo):
    wt, branch = await workspace.create_worktree(project_repo, "run_abc")
    assert branch == "shellmate/run_abc"
    current = await run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt)
    assert current == branch
    base = await run_git("rev-parse", "HEAD", cwd=project_repo)
    assert (await run_git("rev-parse", "HEAD", cwd=wt)) == base
    # second run gets an isolated tree on its own branch
    wt2, _ = await workspace.create_worktree(project_repo, "run_def")
    assert wt2 != wt


async def test_autosave_commits_and_is_idempotent(workspace, project_repo, tmp_path):
    wt, _ = await workspace.create_worktree(project_repo, "run_x")
    (tmp_path / "worktrees" / "run_x" / "new.py").write_text("print('hi')\n")
    sha1 = await workspace.autosave(wt, "shellmate: checkpoint (quota)")
    sha2 = await workspace.autosave(wt, "no changes now")
    assert sha1 == sha2  # nothing new -> same HEAD, no empty commit
    msg = await run_git("log", "-1", "--format=%s %an", cwd=wt)
    assert "checkpoint (quota)" in msg and "ShellMate" in msg
    summary = await workspace.diff_summary(wt)
    assert "commits" in summary


async def test_zero_footprint_project_stays_pure(workspace, project_repo, tmp_path):
    """A project of ANY language must never inherit ShellMate's bookkeeping."""
    wt, _ = await workspace.create_worktree(project_repo, "run_poly")
    root = tmp_path / "worktrees" / "run_poly"
    # a polyglot project: no Python, no assumptions
    (root / "main.go").write_text("package main\n")
    (root / "Cargo.toml").write_text("[package]\nname='x'\n")
    (root / ".shellmate" / "LEDGER.md").write_text("# ledger\n")
    await workspace.autosave(wt, "shellmate: checkpoint (quota)")

    tracked = (await run_git("ls-tree", "-r", "--name-only", "HEAD", cwd=wt)).split()
    assert "main.go" in tracked and "Cargo.toml" in tracked
    assert not any(p.startswith(".shellmate") for p in tracked)

    # metadata churn alone must not produce a commit
    head_before = await run_git("rev-parse", "HEAD", cwd=wt)
    (root / ".shellmate" / "LEDGER.md").write_text("# ledger, updated\n")
    assert (await workspace.autosave(wt, "should be a no-op")) == head_before
    # ...and the run still reads as clean, not perpetually dirty
    assert "uncommitted" not in await workspace.diff_summary(wt)


async def test_adopt_worktree_detects_liveness(workspace, project_repo, tmp_path):
    wt, _ = await workspace.create_worktree(project_repo, "run_live")
    assert await workspace.adopt_worktree(wt)
    assert not await workspace.adopt_worktree(str(tmp_path / "gone"))


def _make_triplet(project_repo):
    p = Project(name="p", path=project_repo)
    t = Task(project_id=p.id, title="Add feature", prompt="Implement X carefully")
    r = Run(task_id=t.id, project_id=p.id, agent="mock", branch="shellmate/run_1")
    return p, t, r


async def test_ledger_lifecycle(workspace, project_repo):
    p, t, r = _make_triplet(project_repo)
    wt, r.branch = await workspace.create_worktree(project_repo, r.id)
    ledger = Ledger(wt)
    ledger.write_initial(t, p, r)
    text = ledger.read()
    assert "Implement X carefully" in text and "## Next steps" in text
    ledger.write_initial(t, p, r)  # second call must not clobber
    ledger.append_progress("state RUNNING -> WAITING_QUOTA")
    assert "WAITING_QUOTA" in ledger.read()
    rp = resume_prompt(ledger.read(), answer="use sqlite")
    assert "do not redo completed work" in rp and "use sqlite" in rp
    assert "LEDGER" in rp
    assert "Quota is available again" in continue_prompt()


async def test_checkpoint_saves_commit_session_and_ledger(workspace, project_repo, store):
    p, t, r = _make_triplet(project_repo)
    await store.upsert_project(p)
    await store.add_task(t)
    r.worktree_path, r.branch = await workspace.create_worktree(project_repo, r.id)
    r.session_id = "sess-9"
    await store.add_run(r)
    Ledger(r.worktree_path).write_initial(t, p, r)

    bus = EventBus(store)
    sub = bus.subscribe(kinds={"checkpoint.saved"})
    ckpt = await Checkpointer(store, workspace, bus).checkpoint(r, reason="quota")
    assert ckpt.git_ref
    assert ckpt.session_id == "sess-9"
    assert "Implement X carefully" in ckpt.ledger
    assert (await store.latest_checkpoint(r.id)).id == ckpt.id
    ev = await sub.__anext__()
    assert ev.data["reason"] == "quota"
    # ShellMate's metadata is deliberately NOT committed into the project
    tracked = await run_git("ls-tree", "-r", "--name-only", "HEAD", cwd=r.worktree_path)
    assert ".shellmate" not in tracked
    # ...but the ledger snapshot lives in the store, so resume still works
    assert "Implement X carefully" in (await store.latest_checkpoint(r.id)).ledger


async def test_resume_context_prefers_native_then_ledger(workspace, project_repo, store):
    p, t, r = _make_triplet(project_repo)
    await store.upsert_project(p)
    await store.add_task(t)
    r.worktree_path, r.branch = await workspace.create_worktree(project_repo, r.id)
    await store.add_run(r)
    Ledger(r.worktree_path).write_initial(t, p, r)
    cp = Checkpointer(store, workspace, EventBus(store))
    await cp.checkpoint(r, "quota")

    r.session_resumable = True
    r.session_id = "sess-native"
    instructions, sid = await cp.resume_context(r, t, p)
    assert sid == "sess-native" and "LEDGER.md" in instructions

    r.session_resumable = False
    instructions2, sid2 = await cp.resume_context(r, t, p, answer="yes, proceed")
    assert sid2 is None
    assert "Implement X carefully" in instructions2 and "yes, proceed" in instructions2


async def test_resume_context_without_any_checkpoint(store, workspace, project_repo):
    p, t, r = _make_triplet(project_repo)
    await store.upsert_project(p)
    await store.add_task(t)
    await store.add_run(r)  # no worktree, no checkpoint (crashed in PREPARING)
    cp = Checkpointer(store, workspace, EventBus(store))
    instructions, sid = await cp.resume_context(r, t, p)
    assert sid is None and "Implement X carefully" in instructions
