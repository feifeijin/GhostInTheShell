"""Workspace Manager: git worktree per run, autosave commits, diff summaries.

Two agents on one project must never share a working tree. Each run gets its own
worktree on its own branch (``shellmate/<run-id>``); checkpoints are autosave
commits with a deterministic committer identity, so agent-authored and
supervisor-authored commits are distinguishable.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

log = logging.getLogger(__name__)

AUTOSAVE_IDENT = ["-c", "user.name=ShellMate", "-c", "user.email=bot@shellmate.local"]
META_DIR = ".shellmate"
BASE_FILE = f"{META_DIR}/base_sha"

# ShellMate's own metadata (ledger, base sha, adapter scratch) lives in the
# worktree but is NEVER committed: your repository must not inherit our
# bookkeeping. Durability is unaffected — every checkpoint snapshots the ledger
# into the state store, and the resume path falls back to that snapshot.
EXCLUDE_META = f":(exclude){META_DIR}"


class GitError(RuntimeError):
    pass


async def run_git(*args: str, cwd: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed ({proc.returncode}): "
                       f"{err.decode(errors='replace').strip()}")
    return out.decode(errors="replace").strip()


class WorkspaceManager:
    def __init__(self, worktrees_dir: str) -> None:
        self.worktrees_dir = Path(worktrees_dir)

    async def validate_project(self, project_path: str) -> None:
        """A registered project must be a git repo with at least one commit."""
        try:
            await run_git("rev-parse", "--is-inside-work-tree", cwd=project_path)
            await run_git("rev-parse", "HEAD", cwd=project_path)
        except (GitError, FileNotFoundError) as exc:
            raise GitError(
                f"project at {project_path} must be a git repository with at least "
                f"one commit: {exc}") from exc

    async def create_worktree(self, project_path: str, run_id: str) -> tuple[str, str]:
        """Create the run's worktree + branch. Returns (worktree_path, branch)."""
        branch = f"shellmate/{run_id}"
        wt_path = self.worktrees_dir / run_id
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        base_sha = await run_git("rev-parse", "HEAD", cwd=project_path)
        await run_git("worktree", "add", "-b", branch, str(wt_path), "HEAD",
                      cwd=project_path)
        meta = wt_path / META_DIR
        meta.mkdir(exist_ok=True)
        (wt_path / BASE_FILE).write_text(base_sha + "\n")
        return str(wt_path), branch

    async def adopt_worktree(self, worktree_path: str) -> bool:
        """Does a previously created worktree still exist and answer git?"""
        try:
            await run_git("rev-parse", "HEAD", cwd=worktree_path)
            return True
        except (GitError, FileNotFoundError):
            return False

    async def autosave(self, worktree_path: str, message: str) -> str | None:
        """Commit the agent's work; return the commit sha (HEAD if nothing to commit).

        ShellMate's own metadata is excluded, so the branch contains only the
        project's own files — whatever language or layout that project uses.
        """
        await run_git("add", "-A", "--", ".", EXCLUDE_META, cwd=worktree_path)
        try:
            await run_git("diff", "--cached", "--quiet", cwd=worktree_path)
            has_staged = False  # exit 0 -> nothing staged
        except GitError:
            has_staged = True  # exit 1 -> staged changes present
        if has_staged:
            await run_git(*AUTOSAVE_IDENT, "commit", "-q", "-m", message, cwd=worktree_path)
        return await run_git("rev-parse", "HEAD", cwd=worktree_path)

    async def diff_summary(self, worktree_path: str) -> str:
        """Human summary of what the run changed since its base."""
        try:
            base = (Path(worktree_path) / BASE_FILE).read_text().strip()
        except OSError:
            base = None
        parts = []
        if base:
            shortstat = await run_git("diff", "--shortstat", f"{base}..HEAD", cwd=worktree_path)
            commits = await run_git("rev-list", "--count", f"{base}..HEAD", cwd=worktree_path)
            parts.append(f"{commits} commits; {shortstat or 'no tracked changes'}")
        dirty = await run_git("status", "--porcelain", "--", ".", EXCLUDE_META,
                              cwd=worktree_path)
        if dirty:
            parts.append(f"{len(dirty.splitlines())} uncommitted paths")
        return " · ".join(parts) if parts else "no changes"

    async def remove_worktree(self, project_path: str, worktree_path: str) -> None:
        """Optional cleanup (not called by default in v0.1 — branches are for review)."""
        await run_git("worktree", "remove", "--force", worktree_path, cwd=project_path)
