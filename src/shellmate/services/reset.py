"""Undoing a test run, without touching anything a human made.

Testing an autonomous agent means running it, looking at what it did, throwing that
away, and running it again. Before this the throwing-away part was three manual
steps in two directories — `rm -rf` the data dir, `git worktree prune`, then hunt
down the branches — and getting it wrong meant either a stale database quietly
steering the next run or a deleted branch somebody wanted.

So the rule here is: **ShellMate may only delete what ShellMate created.** Not
"branches matching a pattern" — branches this database says it made. A branch named
`agent/sprint-32/rs-1` that ShellMate has no record of creating is somebody's work
and is left alone. That is why reset reads the database *before* deleting it.

What is never touched, in any mode:

- ``.shellmate/sprint.yaml`` and everything else in your repository. The sprint
  definition is yours; reset clears executions of it, not it.
- Your project's own branches, remotes, and working tree.
- Anything on a remote. Reset is local. Deleting a pushed branch is a different
  decision — someone may have reviewed it — so it prints the command and stops.

Default is a dry run, because a cleanup tool that does something surprising the
first time you try it is a cleanup tool nobody trusts twice.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from shellmate.core.ports import StateStore
from shellmate.services import pidfile
from shellmate.services.workspace import GitError, run_git

log = logging.getLogger(__name__)


@dataclass
class ResetPlan:
    """What reset would remove. Rendered before anything is deleted."""

    worktrees: list[str] = field(default_factory=list)
    branches: list[tuple[str, str]] = field(default_factory=list)   # (repo, branch)
    published: list[tuple[str, str]] = field(default_factory=list)  # pushed: not ours
    runs: int = 0
    tasks: int = 0
    task_executions: int = 0
    sprint_executions: int = 0
    events: int = 0
    blocked: str = ""       # non-empty -> refuse to act

    @property
    def is_empty(self) -> bool:
        return not (self.worktrees or self.branches or self.runs or self.tasks
                    or self.task_executions or self.sprint_executions)


async def plan(store: StateStore, data_dir: str) -> ResetPlan:
    """Read what a reset would remove. Touches nothing.

    Refuses up front if the daemon is alive: deleting the worktree under a running
    agent produces a confusing half-failure rather than a clean slate.
    """
    result = ResetPlan()
    if pidfile.read(data_dir) is not None:
        result.blocked = ("the daemon is running — `shellmate stop` first, or reset "
                          "would pull the worktrees out from under live agents")
        return result

    projects = {p.id: p for p in await store.list_projects()}

    runs = await store.list_runs()
    result.runs = len(runs)
    result.tasks = len(await store.list_tasks())

    seen: set[tuple[str, str]] = set()
    for run in runs:
        project = projects.get(run.project_id)
        if project is None or not run.branch:
            continue
        key = (project.path, run.branch)
        if key in seen:
            continue
        seen.add(key)
        # A published branch exists somewhere other than this machine. Deleting the
        # local copy of something a colleague may be reviewing is not cleanup.
        if run.published_branch:
            result.published.append(key)
        else:
            result.branches.append(key)
        if run.worktree_path and _exists(run.worktree_path):
            result.worktrees.append(run.worktree_path)

    sprints = await store.list_sprint_executions()
    result.sprint_executions = len(sprints)
    for sx in sprints:
        for tx in await store.list_task_executions(sx.id):
            result.task_executions += 1
            project = projects.get(tx.project_id)
            if project is None or not tx.branch:
                continue
            key = (project.path, tx.branch)
            if key in seen:
                continue
            seen.add(key)
            if tx.published_branch:
                result.published.append(key)
            else:
                result.branches.append(key)
            if tx.worktree_path and _exists(tx.worktree_path):
                result.worktrees.append(tx.worktree_path)

    result.events = len(await store.tail_events(n=100_000))
    return result


async def apply(plan_: ResetPlan, data_dir: str, *, keep_projects: bool = True) -> list[str]:
    """Carry out a plan. Returns a line per action, including what failed.

    Failures are reported rather than raised. Half the point of reset is to recover
    from a previous run that ended badly, so a worktree git has already forgotten
    must not stop the rest of the cleanup.
    """
    done: list[str] = []
    if plan_.blocked:
        return [f"refused: {plan_.blocked}"]

    for path in plan_.worktrees:
        repo = _repo_for(path)
        try:
            if repo:
                await run_git("worktree", "remove", "--force", path, cwd=repo)
            else:
                shutil.rmtree(path, ignore_errors=True)
            done.append(f"removed worktree {path}")
        except GitError as exc:
            shutil.rmtree(path, ignore_errors=True)
            done.append(f"removed worktree {path} (git objected: {_short(exc)})")

    for repo, branch in plan_.branches:
        try:
            await run_git("worktree", "prune", cwd=repo)
            await run_git("branch", "-D", branch, cwd=repo)
            done.append(f"deleted branch {branch}")
        except GitError as exc:
            done.append(f"could not delete {branch}: {_short(exc)}")

    for repo, branch in plan_.published:
        done.append(f"kept {branch} (published; `git -C {repo} branch -D {branch}` "
                    f"and `git -C {repo} push origin --delete {branch}` to remove)")

    done.append(f"cleared {_delete_database(data_dir)}"
                + (" (projects will need re-registering)" if not keep_projects else ""))
    return done


def _exists(path: str) -> bool:
    """Sync on purpose: a stat is microseconds, and threading it would not make the
    surrounding loop any less sequential."""
    return Path(path).exists()


def _delete_database(data_dir: str) -> str:
    """Remove the database and its write-ahead log.

    The -wal and -shm files matter: deleting only the .db leaves a WAL that the next
    connection half-recovers, which looks like a reset that did not take.
    """
    db = Path(data_dir).expanduser() / "shellmate.db"
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(db) + suffix)
        if target.exists():
            target.unlink()
    return db.name


def _repo_for(worktree_path: str) -> str | None:
    """The main checkout a worktree belongs to, read from its .git pointer file."""
    pointer = Path(worktree_path) / ".git"
    try:
        text = pointer.read_text().strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text.split(":", 1)[1].strip())
    # .../<repo>/.git/worktrees/<name> -> .../<repo>
    for parent in gitdir.parents:
        if parent.name == ".git":
            return str(parent.parent)
    return None


def _short(exc: Exception) -> str:
    return str(exc).strip().splitlines()[-1][:120] if str(exc).strip() else "unknown"


def render(plan_: ResetPlan) -> str:
    if plan_.blocked:
        return f"refused: {plan_.blocked}"
    if plan_.is_empty:
        return "nothing to reset — no runs, worktrees or branches on record"

    out = ["This would remove:"]
    if plan_.worktrees:
        out.append(f"\n  worktrees ({len(plan_.worktrees)})")
        out += [f"    {p}" for p in plan_.worktrees]
    if plan_.branches:
        out.append(f"\n  branches ({len(plan_.branches)})")
        out += [f"    {b}  in {r}" for r, b in plan_.branches]
    out.append(f"\n  database rows: {plan_.runs} runs, {plan_.tasks} tasks, "
               f"{plan_.task_executions} task executions, "
               f"{plan_.sprint_executions} sprints, {plan_.events} events")
    if plan_.published:
        out.append(f"\n  kept, because they were published ({len(plan_.published)}):")
        out += [f"    {b}" for _, b in plan_.published]
    out.append("\nUntouched: your repository, its own branches, and "
               ".shellmate/sprint.yaml.")
    out.append("Re-run with --yes to go ahead.")
    return "\n".join(out)
