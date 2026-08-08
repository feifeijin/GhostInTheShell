"""Cleaning up after a finished run — carefully.

Every run leaves a worktree and a branch behind. That is deliberate: v0.1 decided
branches are for review, and deleting them automatically would be the single most
destructive thing ShellMate could do. Weeks of use, though, leave a directory of
worktrees and a `git branch` listing nobody can read.

So archiving exists, and it is built around one rule:

> **Never delete work that is not already somewhere else.**

An unmerged branch is refused. Not warned about — refused. `--force` exists because
a run that produced nothing useful is common, but it has to be typed, and the refusal
message says exactly what to type. The asymmetry is the point: an unnecessary refusal
costs a second, and deleting an afternoon of agent work costs the afternoon.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Project, Run
from shellmate.core.ports import StateStore
from shellmate.services.bus import EventBus
from shellmate.services.workspace import GitError, WorkspaceManager

log = logging.getLogger(__name__)


class ArchiveRefused(RuntimeError):
    """Archiving would have destroyed something. Carries the remedy in its message."""


@dataclass
class ArchiveResult:
    run_id: str
    worktree_removed: bool = False
    branch_deleted: bool = False
    branch: str = ""
    detail: str = ""

    def __str__(self) -> str:
        parts = []
        if self.worktree_removed:
            parts.append("worktree removed")
        if self.branch_deleted:
            parts.append(f"branch {self.branch} deleted")
        return f"{self.run_id}: " + (", ".join(parts) or self.detail or "nothing to do")


class Archiver:
    def __init__(self, store: StateStore, bus: EventBus,
                 workspace: WorkspaceManager) -> None:
        self.store = store
        self.bus = bus
        self.workspace = workspace

    async def archive(self, run: Run, project: Project, *, force: bool = False,
                      keep_branch: bool = False) -> ArchiveResult:
        if run.state not in fsm.TERMINAL_STATES:
            raise ArchiveRefused(
                f"{run.id} is {run.state.value} — only a finished run can be "
                f"archived. Cancel it first: `shellmate run cancel {run.id}`")

        result = ArchiveResult(run_id=run.id, branch=run.branch or "")

        if run.branch and not keep_branch:
            await self._check_safe_to_delete(run, project, force)

        if run.worktree_path:
            try:
                await self.workspace.remove_worktree(project.path, run.worktree_path)
                result.worktree_removed = True
            except GitError as exc:
                # A worktree the operator already deleted by hand is not a failure.
                log.info("worktree for %s already gone: %s", run.id, exc)
                result.detail = "worktree was already gone"

        if run.branch and not keep_branch:
            try:
                await self.workspace.delete_branch(project.path, run.branch, force=True)
                result.branch_deleted = True
            except GitError as exc:
                result.detail = f"branch not deleted: {exc}"

        run.worktree_path = None
        await self.store.update_run(run)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.RUN_STATE, run_id=run.id, task_id=run.task_id,
            project_id=project.id,
            data={"to": run.state.value, "note": f"archived: {result}"}))
        return result

    async def _check_safe_to_delete(self, run: Run, project: Project,
                                    force: bool) -> None:
        if not await self.workspace.branch_exists(project.path, run.branch):
            return
        if force:
            return
        if run.pr_url:
            # A pushed branch with an open PR exists on the remote; deleting the
            # local copy loses nothing.
            return
        if await self.workspace.is_merged(project.path, run.branch):
            return
        default = await self.workspace.default_branch(project.path)
        raise ArchiveRefused(
            f"{run.branch} is not merged into {default} and was never pushed — "
            f"archiving would delete the only copy of that work.\n"
            f"Look at it first:  git log {default}..{run.branch}\n"
            f"Then either merge it, or archive with --force if it is worth nothing.")

    async def archivable(self, project_id: str | None = None) -> list[Run]:
        """Finished runs that still hold a worktree. The candidates for cleanup."""
        runs = await self.store.list_runs(states=list(fsm.TERMINAL_STATES))
        return [r for r in runs
                if r.worktree_path
                and (project_id is None or r.project_id == project_id)]
