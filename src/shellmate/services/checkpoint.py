"""Checkpointer: git commit + session id + ledger snapshot, atomically recorded.

Resume correctness is the product guarantee; this module owns it.
"""

from __future__ import annotations

import logging

from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Checkpoint, Project, Run, Task
from shellmate.core.ports import StateStore
from shellmate.services.bus import EventBus
from shellmate.services.ledger import Ledger, continue_prompt, resume_prompt
from shellmate.services.workspace import GitError, WorkspaceManager

log = logging.getLogger(__name__)


class Checkpointer:
    def __init__(self, store: StateStore, workspace: WorkspaceManager, bus: EventBus) -> None:
        self.store = store
        self.workspace = workspace
        self.bus = bus

    async def checkpoint(self, run: Run, reason: str,
                         exclude: set[str] | None = None) -> Checkpoint:
        git_ref: str | None = None
        ledger_text = ""
        if run.worktree_path:
            ledger = Ledger(run.worktree_path)
            ledger.append_progress(f"checkpoint ({reason})")
            ledger_text = ledger.read()
            try:
                git_ref = await self.workspace.autosave(
                    run.worktree_path, f"shellmate: checkpoint ({reason})",
                    exclude=exclude)
            except GitError:
                log.exception("autosave failed for run %s; checkpoint continues without ref",
                              run.id)
        ckpt = Checkpoint(run_id=run.id, git_ref=git_ref, session_id=run.session_id,
                          ledger=ledger_text, reason=reason)
        await self.store.add_checkpoint(ckpt)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.CHECKPOINT_SAVED, run_id=run.id, task_id=run.task_id,
            project_id=run.project_id,
            data={"reason": reason, "git_ref": git_ref, "session_id": run.session_id}))
        return ckpt

    async def resume_context(self, run: Run, task: Task, project: Project,
                             answer: str | None = None,
                             gate_feedback: str | None = None) -> tuple[str, str | None]:
        """Build (instructions, resume_session_id) for restarting a run's work.

        Native session resume when we can; ledger re-prompt when we must.
        The ledger path must work even with no checkpoint row (crash before first
        checkpoint): the worktree's ledger file, or the task prompt itself, suffices.
        """
        ckpt = await self.store.latest_checkpoint(run.id)
        session_id = (ckpt.session_id if ckpt and ckpt.session_id else run.session_id)
        if run.session_resumable and session_id:
            return continue_prompt(answer=answer, gate_feedback=gate_feedback), session_id

        ledger_text = ""
        if run.worktree_path:
            ledger_text = Ledger(run.worktree_path).read()
        if not ledger_text and ckpt:
            ledger_text = ckpt.ledger
        if not ledger_text:
            ledger_text = f"## Goal\n\n{task.prompt}\n"
        return resume_prompt(ledger_text, answer=answer, gate_feedback=gate_feedback), None
