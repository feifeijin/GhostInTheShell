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


# ── a ledger that is not ours ───────────────────────────────────────────────
"""Appended by the ledger-ownership fix."""


def _run(task_id="task_1", tx=None):
    from shellmate.core.models import Run
    return Run(task_id=task_id, project_id="p", agent="mock", task_execution_id=tx)


def _task(title="Fix the bug", prompt="fix it"):
    from shellmate.core.models import Task
    return Task(project_id="p", title=title, prompt=prompt)


def _project():
    from shellmate.core.models import Project
    return Project(name="app", path="/tmp/app")


def test_a_fresh_worktree_gets_a_stamped_ledger(tmp_path):
    from shellmate.services.ledger import Ledger, owner_of
    led = Ledger(str(tmp_path))
    assert led.write_initial(_task(), _project(), _run()) == ""
    assert led.owner() == owner_of(_run())


def test_our_own_ledger_is_never_touched(tmp_path):
    """This is the resume path. Rewriting it would destroy the run's memory."""
    from shellmate.services.ledger import Ledger
    led = Ledger(str(tmp_path))
    led.write_initial(_task(), _project(), _run())
    led.append_progress("did half the work")

    assert led.write_initial(_task(), _project(), _run()) == ""
    assert "did half the work" in led.read()


def test_a_ledger_from_another_task_is_set_aside(tmp_path):
    """The real failure: LEDGER.md committed to master, inherited by every
    worktree, ending in "Done." — so the agent concludes there is nothing to do."""
    from shellmate.services.ledger import LEDGER_PATH, SUPERSEDED_PATH, Ledger
    led = Ledger(str(tmp_path))
    led.write_initial(_task(title="Toolbar Tools link"), _project(), _run("task_old"))
    led.append_progress("Done. Committed to branch shellmate/run_b4f796c554.")

    note = led.write_initial(_task(title="Fix MySpy"), _project(), _run("task_new"))

    assert "task_old" in note and SUPERSEDED_PATH in note
    current = (tmp_path / LEDGER_PATH).read_text()
    assert "Fix MySpy" in current
    assert "Done." not in current, "the agent would read this as its own history"
    kept = (tmp_path / SUPERSEDED_PATH).read_text()
    assert "Toolbar Tools link" in kept, "the old record was destroyed, not archived"


def test_an_unmarked_ledger_is_treated_as_foreign(tmp_path):
    """A file from before ledgers were stamped, or one a human wrote. Either way
    we cannot vouch for the history, so we do not claim it."""
    from shellmate.services.ledger import LEDGER_PATH, Ledger
    (tmp_path / ".shellmate").mkdir()
    (tmp_path / LEDGER_PATH).write_text("# Task Ledger — something\n\n## Next steps\n- Done\n")

    note = Ledger(str(tmp_path)).write_initial(_task(), _project(), _run())

    assert "not written by ShellMate" in note
    assert "Done" not in (tmp_path / LEDGER_PATH).read_text()


def test_a_reviewer_run_keeps_the_developers_ledger(tmp_path):
    """A sprint task is many Runs sharing one worktree. Keying ownership on the
    Run would make the reviewer throw away everything the developer recorded."""
    from shellmate.services.ledger import Ledger
    led = Ledger(str(tmp_path))
    dev = _run("task_dev", tx="tx_1")
    led.write_initial(_task(), _project(), dev)
    led.append_progress("developer finished the fix")

    reviewer = _run("task_review", tx="tx_1")     # different Run, same Task
    assert led.write_initial(_task(), _project(), reviewer) == ""
    assert "developer finished the fix" in led.read()


def test_the_marker_survives_a_round_trip_through_the_resume_prompt(tmp_path):
    from shellmate.services.ledger import Ledger, resume_prompt
    led = Ledger(str(tmp_path))
    led.write_initial(_task(), _project(), _run())
    assert "Continue from '## Next steps'" in resume_prompt(led.read())
