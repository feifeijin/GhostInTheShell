"""Task-owned branch and worktree (ADR-0003).

v0.1's rule was one Run = one branch = one PR. Scrum breaks that: a Task with three
Subtasks, two review-fix rounds and a PR fix is six Runs that must produce **one**
branch and **one** pull request. So worktree ownership moves up a level — from the
Run to the Task execution — and every Run for that Task attaches to the same tree.

The Run FSM is untouched; only the question "whose worktree is this?" changes.
"""

from __future__ import annotations

import logging
import re

from shellmate.core.models import Project, RunState, TaskExecution
from shellmate.core.ports import StateStore
from shellmate.core.scrum import TaskRef
from shellmate.services.workspace import WorkspaceManager

log = logging.getLogger(__name__)

BRANCH_PREFIX = "agent"
MAX_SLUG = 40

# Runs that are actively holding the Task's worktree. A second concurrent Run on the
# same Task would have two agents editing one tree — the exact corruption worktree
# isolation exists to prevent.
ACTIVE_RUN_STATES = [RunState.QUEUED, RunState.PREPARING, RunState.RUNNING,
                     RunState.RESUMING, RunState.FINALIZING, RunState.PUBLISHING,
                     RunState.ADOPTING, RunState.WAITING_QUOTA, RunState.WAITING_INPUT,
                     RunState.WAITING_APPROVAL, RunState.PAUSED]


def _slug(text: str, fallback: str = "task") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:MAX_SLUG]
    return s.rstrip("-") or fallback


def task_branch_name(sprint_name: str, task: TaskRef) -> str:
    """``agent/<sprint>/<task-id>-<slug>`` — readable in a PR list, traceable to the
    tracker, and stable across every Run that works on the Task."""
    sprint_part = _slug(sprint_name, "sprint")
    task_part = _slug(f"{task.id} {task.title}", task.id or "task")
    return f"{BRANCH_PREFIX}/{sprint_part}/{task_part}"


class TaskWorkspace:
    """Owns the mapping from a Task execution to its worktree and branch."""

    def __init__(self, store: StateStore, workspace: WorkspaceManager) -> None:
        self.store = store
        self.workspace = workspace

    async def ensure(self, tx: TaskExecution, project: Project, sprint_name: str,
                     task: TaskRef, base: str = "HEAD") -> TaskExecution:
        """Give the Task execution a worktree and branch, or reuse what it has.

        Safe to call before every Run: the second call adopts the first one's tree.
        """
        if tx.worktree_path and await self.workspace.adopt_worktree(tx.worktree_path):
            return tx

        branch = tx.branch or task_branch_name(sprint_name, task)
        # The worktree directory is keyed by the *execution* id, not the external task
        # id: external ids may contain characters that are illegal in paths, and a
        # re-run of the same task must not collide with a stale directory.
        path, branch = await self.workspace.ensure_worktree(
            project.path, tx.id, branch, base=base)
        tx.worktree_path, tx.branch = path, branch
        await self.store.upsert_task_execution(tx)
        log.info("task %s -> branch %s", tx.external_task_id, branch)
        return tx

    async def active_run(self, tx: TaskExecution):
        """The Run currently holding this Task's worktree, if any."""
        runs = await self.store.list_runs(states=ACTIVE_RUN_STATES)
        for run in runs:
            if run.task_execution_id == tx.id:
                return run
        return None

    async def can_start_run(self, tx: TaskExecution) -> tuple[bool, str]:
        """One active Run per Task; many Tasks in parallel."""
        existing = await self.active_run(tx)
        if existing is not None:
            return False, (f"task {tx.external_task_id} already has an active run "
                           f"{existing.id} ({existing.state.value})")
        return True, "ready"

    async def diff_summary(self, tx: TaskExecution) -> str:
        if not tx.worktree_path:
            return "no worktree"
        try:
            return await self.workspace.diff_summary(tx.worktree_path)
        except Exception:  # noqa: BLE001 - a summary must never break a run
            return "diff unavailable"
