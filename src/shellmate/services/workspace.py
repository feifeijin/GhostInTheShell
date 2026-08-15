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

    async def ensure_worktree(self, project_path: str, owner_id: str, branch: str,
                              base: str = "HEAD") -> tuple[str, str]:
        """Create the owner's worktree + branch, or adopt it if it already exists.

        **Idempotent by design (ADR-0003).** In v0.1 the owner was a Run and this was
        called exactly once. In v0.2 the owner is a Task execution and this is called
        by every Run that works on that Task — developer, reviewer, fix — so calling
        it again must return the same worktree rather than fail or fork a branch.

        Returns (worktree_path, branch).
        """
        wt_path = self.worktrees_dir / owner_id
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        if wt_path.exists() and await self.adopt_worktree(str(wt_path)):
            current = await run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=str(wt_path))
            if current != branch:
                # Someone (a human, or a bug) moved our worktree off its branch. Say so
                # loudly: silently switching would discard or mix work.
                raise GitError(
                    f"worktree {wt_path} is on branch '{current}', expected '{branch}' — "
                    f"resolve manually before ShellMate continues")
            return str(wt_path), branch

        base_sha = await run_git("rev-parse", base, cwd=project_path)
        await run_git("worktree", "add", "-b", branch, str(wt_path), base,
                      cwd=project_path)
        meta = wt_path / META_DIR
        meta.mkdir(exist_ok=True)
        (wt_path / BASE_FILE).write_text(base_sha + "\n")
        return str(wt_path), branch

    def share_into(self, project_path: str, worktree_path: str,
                   paths: list[str]) -> list[str]:
        """Symlink gitignored toolchain directories from the main checkout.

        A git worktree shares `.git` but **not** gitignored files, so a JS project's
        `node_modules` is simply absent and every gate dies with `command not found`.
        ShellMate learned this the expensive way: its first real sprint produced a
        correct fix it could not compile, and burned a quota window hand-verifying
        types because it had no `vue-tsc`.

        Symlinks rather than copies: 520MB per worktree is not a real option, and the
        shared paths are gitignored so they can never be committed. The cost is that
        two concurrent runs share one `node_modules` — fine for reading, which is all
        a gate does, and a reason not to let agents install.

        Returns the paths actually linked. A missing source is skipped quietly: a
        project that lists `.venv` on a machine that has none is not an error.
        """
        linked: list[str] = []
        root = Path(project_path)
        target_root = Path(worktree_path)
        for rel in paths:
            rel = rel.strip().lstrip("/")
            if not rel or ".." in Path(rel).parts:
                log.warning("refusing to share suspicious path %r", rel)
                continue
            source = root / rel
            if not source.exists():
                log.info("share path %s does not exist in %s; skipping", rel, root)
                continue
            dest = target_root / rel
            if dest.exists() or dest.is_symlink():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                dest.symlink_to(source, target_is_directory=source.is_dir())
                linked.append(rel)
            except OSError as exc:
                log.warning("could not share %s into %s: %s", rel, dest, exc)
        if linked:
            log.info("shared %s into %s", ", ".join(linked), worktree_path)
        return linked

    async def create_worktree(self, project_path: str, run_id: str) -> tuple[str, str]:
        """v0.1 compatibility: one worktree per Run, branch ``shellmate/<run-id>``."""
        return await self.ensure_worktree(project_path, run_id, f"shellmate/{run_id}")

    async def adopt_worktree(self, worktree_path: str) -> bool:
        """Does a previously created worktree still exist and answer git?"""
        try:
            await run_git("rev-parse", "HEAD", cwd=worktree_path)
            return True
        except (GitError, FileNotFoundError):
            return False

    async def dirty_paths(self, worktree_path: str) -> set[str]:
        """Files git currently sees as changed. Used to tell the agent's work from
        the build's — a snapshot before gates run, compared after."""
        try:
            out = await run_git("status", "--porcelain", "-z", cwd=worktree_path)
        except GitError:
            return set()
        paths = set()
        for entry in out.split("\0"):
            if len(entry) > 3:
                paths.add(entry[3:].strip())
        return paths

    async def autosave(self, worktree_path: str, message: str,
                       exclude: set[str] | None = None) -> str | None:
        """Commit the agent's work; return the commit sha (HEAD if nothing to commit).

        ShellMate's own metadata is excluded, so the branch contains only the
        project's own files — whatever language or layout that project uses.

        ``exclude`` additionally drops files the *gates* touched. A `prebuild` step
        that regenerates a sitemap, a formatter that rewrites a lockfile: those are
        artifacts of verification, not of the work, and committing them puts noise
        in every diff a human has to review. ShellMate's first real sprint shipped
        24 lines of regenerated `sitemap.xml` this way.
        """
        pathspecs = [".", EXCLUDE_META]
        for rel in sorted(exclude or ()):
            pathspecs.append(f":(exclude){rel}")
        await run_git("add", "-A", "--", *pathspecs, cwd=worktree_path)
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

    async def is_merged(self, project_path: str, branch: str,
                        into: str | None = None) -> bool:
        """Is every commit on ``branch`` already reachable from ``into``?

        This is the safety interlock for archiving. `git branch -d` asks the same
        question, but only against the *current* HEAD; asking explicitly means the
        answer does not depend on what the operator happened to have checked out.
        """
        target = into or await self.default_branch(project_path)
        try:
            merged = await run_git("branch", "--format=%(refname:short)",
                                   "--merged", target, cwd=project_path)
        except GitError:
            return False
        return branch in merged.split()

    async def default_branch(self, project_path: str) -> str:
        """The repo's own default branch, however it is named.

        `main` is not a safe assumption — this project's own repository is on
        `master`, which is exactly the kind of detail that turns cleanup into data
        loss if guessed.
        """
        for args in (("symbolic-ref", "--short", "refs/remotes/origin/HEAD"),
                     ("rev-parse", "--abbrev-ref", "HEAD")):
            try:
                name = await run_git(*args, cwd=project_path)
            except GitError:
                continue
            if name:
                return name.rsplit("/", 1)[-1]
        return "main"

    async def delete_branch(self, project_path: str, branch: str,
                            force: bool = False) -> None:
        await run_git("branch", "-D" if force else "-d", branch, cwd=project_path)

    async def branch_exists(self, project_path: str, branch: str) -> bool:
        try:
            await run_git("rev-parse", "--verify", f"refs/heads/{branch}",
                          cwd=project_path)
            return True
        except GitError:
            return False
