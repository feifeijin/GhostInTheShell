"""GitHub provider: push with the operator's git auth, open PRs with the `gh` CLI.

Credentials principle (ARCHITECTURE.md §15.1): this adapter stores nothing. Pushing
uses whatever git already uses (SSH agent, credential helper); PR creation shells out
to `gh`, which carries its own login. If `git push` and `gh` work in the operator's
shell, publishing works — and a compromised ShellMate leaks no new secret.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from typing import Any

from shellmate.core.ports import PublishError, PublishResult

log = logging.getLogger(__name__)

# Failures no retry can fix — a human must act.
_FATAL_MARKERS = [
    "permission denied",
    "authentication failed",
    "could not read username",
    "invalid username or password",
    "gh auth login",
    "not logged into",
    "403",
    "protected branch",
    "refusing to allow",
]


def _is_fatal(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in _FATAL_MARKERS)


async def _run(*args: str, cwd: str, timeout: float = 120.0) -> tuple[int, str]:
    """Run a command, returning (exit code, combined output)."""
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise PublishError(f"`{args[0]}` timed out after {timeout:.0f}s",
                           error_class="publish_timeout") from None
    return proc.returncode, out.decode(errors="replace").strip()


class GitHubProvider:
    name = "github"

    def __init__(self, gh_bin: str = "gh", git_bin: str = "git") -> None:
        self.gh_bin = gh_bin
        self.git_bin = git_bin

    async def available(self) -> tuple[bool, str]:
        if shutil.which(self.git_bin) is None:
            return False, "git is not installed"
        if shutil.which(self.gh_bin) is None:
            return False, ("the GitHub CLI (`gh`) is not installed — install it and run "
                           "`gh auth login`; ShellMate uses your login, it stores no token")
        code, out = await _run(self.gh_bin, "auth", "status", cwd=".", timeout=30)
        if code != 0:
            return False, f"`gh` is not authenticated — run `gh auth login` ({out[:160]})"
        return True, "gh authenticated"

    # -- git ---------------------------------------------------------------
    async def push(self, repo_path: str, local_branch: str, remote_branch: str,
                   remote: str = "origin", force: bool = False) -> None:
        refspec = f"{local_branch}:refs/heads/{remote_branch}"
        args = [self.git_bin, "push", "--set-upstream"]
        if force:
            # Only ever safe because remote_branch is a name ShellMate itself created.
            args.append("--force-with-lease")
        args += [remote, refspec]
        code, out = await _run(*args, cwd=repo_path)
        if code != 0:
            raise PublishError(f"git push failed: {out[:400]}", fatal=_is_fatal(out),
                               error_class="push_failed")

    # -- pull requests -----------------------------------------------------
    async def open_or_update_pr(self, repo_path: str, head: str, base: str | None,
                                title: str, body: str) -> PublishResult:
        existing = await self._find_pr(repo_path, head)
        if existing:
            code, out = await _run(self.gh_bin, "pr", "edit", head,
                                   "--title", title, "--body", body, cwd=repo_path)
            if code != 0:
                raise PublishError(f"gh pr edit failed: {out[:400]}", fatal=_is_fatal(out),
                                   error_class="pr_update_failed")
            return PublishResult(branch=head, pr_url=existing, created=False,
                                 detail="updated existing pull request")

        args = [self.gh_bin, "pr", "create", "--head", head,
                "--title", title, "--body", body]
        if base:
            args += ["--base", base]
        code, out = await _run(*args, cwd=repo_path)
        if code != 0:
            # A PR may have appeared between our check and this call.
            if "already exists" in out.lower():
                url = await self._find_pr(repo_path, head)
                return PublishResult(branch=head, pr_url=url, created=False,
                                     detail="pull request already existed")
            raise PublishError(f"gh pr create failed: {out[:400]}", fatal=_is_fatal(out),
                               error_class="pr_create_failed")
        url = next((ln.strip() for ln in out.splitlines()
                    if ln.strip().startswith("http")), None)
        return PublishResult(branch=head, pr_url=url, created=True,
                             detail="opened pull request")

    async def _find_pr(self, repo_path: str, head: str) -> str | None:
        code, out = await _run(self.gh_bin, "pr", "list", "--head", head,
                               "--state", "open", "--json", "url", cwd=repo_path, timeout=60)
        if code != 0:
            return None
        try:
            items = json.loads(out or "[]")
        except json.JSONDecodeError:
            return None
        return items[0]["url"] if items else None

    async def pr_status(self, repo_path: str, head: str) -> dict[str, Any]:
        """Check rollup for the branch's PR — the input to the v0.3 CI feedback loop."""
        code, out = await _run(self.gh_bin, "pr", "view", head, "--json",
                               "url,state,statusCheckRollup", cwd=repo_path, timeout=60)
        if code != 0:
            return {"available": False, "detail": out[:200]}
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return {"available": False, "detail": "unparseable gh output"}
        checks = data.get("statusCheckRollup") or []
        failing = [c for c in checks
                   if str(c.get("conclusion", "")).upper() in {"FAILURE", "TIMED_OUT",
                                                               "CANCELLED", "ACTION_REQUIRED"}]
        pending = [c for c in checks if not c.get("conclusion")]
        return {"available": True, "url": data.get("url"), "state": data.get("state"),
                "checks": len(checks), "failing": failing, "pending": len(pending)}
