"""Publish service: turn a finished run into a pushed branch and a pull request.

Two ideas carry the design:

1. **The PR body is the ledger.** The ledger was built as a resume mechanism, but it
   already holds goal, plan, progress and open questions — which is a better PR
   description than most humans write. Reusing it costs nothing.
2. **Names for humans.** ``shellmate/run_b4f796c554`` is right for a local scratch
   branch and wrong on a PR list, so the pushed branch gets a slug from the task title.
"""

from __future__ import annotations

import logging
import re

from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import Project, Run, Task
from shellmate.core.ports import PublishError, PublishResult, StateStore, VcsProvider
from shellmate.services.bus import EventBus
from shellmate.services.ledger import Ledger

log = logging.getLogger(__name__)

BRANCH_PREFIX = "agent"
MAX_SLUG_LEN = 48


def slugify(text: str, fallback: str = "task") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = slug[:MAX_SLUG_LEN].rstrip("-")
    return slug or fallback


def branch_name_for(task: Task, run: Run) -> str:
    """Human-readable, collision-proof: agent/<slug>-<short run id>."""
    short = run.id.split("_", 1)[-1][:6]
    return f"{BRANCH_PREFIX}/{slugify(task.title)}-{short}"


def pr_title_for(task: Task) -> str:
    return task.title.strip() or "Automated change"


def pr_body_for(run: Run, task: Task, project: Project, ledger_text: str,
                gate_summary: str = "") -> str:
    """Compose the PR description from the run's own record."""
    tokens = run.usage.tokens_in + run.usage.tokens_out
    parts = [
        ledger_text.strip() or f"## Goal\n\n{task.prompt}",
        "",
        "---",
        "",
        "### Run record",
        "",
        f"- Produced unattended by ShellMate — run `{run.id}`, agent `{run.agent}`,"
        f" attempt {run.attempt}",
        f"- Local branch: `{run.branch}`",
        f"- Gates: {gate_summary or (', '.join(project.gates) if project.gates else 'none configured')}",
        f"- Usage: {tokens:,} tokens (~${run.usage.cost_usd:.2f} at list API prices;"
        f" subscription usage is charged against quota, not billed)",
        "",
        "Review before merging: this branch was written by an AI agent without human"
        " supervision.",
    ]
    return "\n".join(parts)


class Publisher:
    """Owns the publish step. Idempotent: safe to call again after a crash or retry."""

    def __init__(self, store: StateStore, bus: EventBus,
                 provider: VcsProvider | None = None) -> None:
        self.store = store
        self.bus = bus
        self.provider = provider

    def enabled_for(self, project: Project) -> bool:
        return bool(project.publish and self.provider is not None)

    async def publish(self, run: Run, task: Task, project: Project,
                      gate_summary: str = "",
                      remote_branch: str | None = None,
                      title: str | None = None,
                      force: bool | None = None) -> PublishResult:
        """Push the run's branch and open or update its pull request.

        ``remote_branch`` and ``title`` let a Scrum Task own the naming. Without
        them the v0.1 rule applies — one Run, one branch, one PR — but a Task made
        of six Runs must produce **one** pull request, so the caller supplies the
        Task's branch and the tracker's title instead.
        """
        if self.provider is None:  # pragma: no cover - guarded by enabled_for
            raise PublishError("no VCS provider configured", fatal=True,
                               error_class="publish_unconfigured")

        ok, why = await self.provider.available()
        if not ok:
            raise PublishError(why, fatal=True, error_class="publish_unavailable")

        remote_branch = remote_branch or run.published_branch or branch_name_for(task, run)
        # Force means "we have pushed this exact branch before", never "the names
        # differ" — a first push must never be forced, even when the caller supplied
        # the branch name. A Task re-pushing after rework passes force=True itself.
        already_published = bool(run.published_branch) if force is None else force
        ledger_text = Ledger(run.worktree_path).read() if run.worktree_path else ""

        # force is safe here and only here: the remote branch is one we named and own.
        await self.provider.push(project.path, run.branch, remote_branch,
                                 remote=project.remote, force=already_published)

        run.published_branch = remote_branch
        await self.store.update_run(run)

        result = await self.provider.open_or_update_pr(
            project.path, head=remote_branch, base=project.base_branch,
            title=title or pr_title_for(task),
            body=pr_body_for(run, task, project, ledger_text, gate_summary))

        run.pr_url = result.pr_url
        await self.store.update_run(run)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.PUBLISHED, run_id=run.id, task_id=task.id,
            project_id=project.id,
            data={"branch": remote_branch, "pr_url": result.pr_url,
                  "created": result.created, "detail": result.detail}))
        log.info("published run %s -> %s (%s)", run.id, result.pr_url, result.detail)
        return result
