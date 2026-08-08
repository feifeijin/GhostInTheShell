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

from shellmate.core.ports import (
    MergeResult,
    PrState,
    PublishError,
    PublishResult,
    ReviewComment,
)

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
        failing = [c for c in checks if _check_failed(c)]
        pending = [c for c in checks if _check_pending(c)]
        return {"available": True, "url": data.get("url"), "state": data.get("state"),
                "checks": len(checks), "failing": failing, "pending": len(pending)}

    async def pr_state(self, repo_path: str, head: str) -> PrState:
        """Normalized state. A branch with no PR yields ``exists=False`` rather than
        an error — 'not published yet' is an ordinary condition, not a failure."""
        code, out = await _run(
            self.gh_bin, "pr", "view", head, "--json",
            "url,state,mergeable,statusCheckRollup,reviewDecision,latestReviews",
            cwd=repo_path, timeout=60)
        if code != 0:
            low = out.lower()
            if "no pull requests found" in low or "no pr found" in low:
                return PrState(exists=False, detail="no pull request for this branch")
            return PrState(exists=False, detail=out[:200])
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return PrState(exists=False, detail="unparseable gh output")
        return _parse_pr_state(data)

    async def pr_reviews(self, repo_path: str, head: str) -> list[ReviewComment]:
        """Unresolved review feedback: inline threads first, then top-level reviews.

        Inline threads carry ``isResolved``, which is only in GraphQL — so that is
        what we ask for. If GraphQL is unavailable (older `gh`, GHES), we degrade to
        the REST review list rather than returning nothing: silently reporting "no
        feedback" would make ShellMate merge over a reviewer's objection.
        """
        comments = await self._threads_graphql(repo_path, head)
        if comments is None:
            comments = await self._reviews_rest(repo_path, head)
        return comments

    async def _threads_graphql(self, repo_path: str,
                               head: str) -> list[ReviewComment] | None:
        code, out = await _run(
            self.gh_bin, "api", "graphql",
            "-F", f"branch={head}", "-F", "owner={owner}", "-F", "repo={repo}",
            "-f", "query=" + _THREADS_QUERY, cwd=repo_path, timeout=60)
        if code != 0:
            log.debug("graphql review threads unavailable: %s", out[:200])
            return None
        try:
            prs = (json.loads(out)["data"]["repository"]["pullRequests"]["nodes"])
        except (json.JSONDecodeError, KeyError, TypeError):
            return None
        if not prs:
            return []
        return _parse_threads(prs[0])

    async def _reviews_rest(self, repo_path: str, head: str) -> list[ReviewComment]:
        code, out = await _run(self.gh_bin, "pr", "view", head, "--json",
                               "reviews,comments", cwd=repo_path, timeout=60)
        if code != 0:
            return []
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return []
        return _parse_rest_reviews(data)

    async def merge(self, repo_path: str, head: str,
                    method: str = "squash") -> MergeResult:
        """Merge the PR. The caller decides *whether*; this only decides *how*.

        `--delete-branch` is deliberately omitted: the worktree still points at that
        branch, and deleting remote state the operator did not ask us to delete is
        exactly the kind of surprise that loses trust.
        """
        flag = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}.get(method)
        if flag is None:
            return MergeResult(merged=False, detail=f"unknown merge method {method!r}")
        code, out = await _run(self.gh_bin, "pr", "merge", head, flag, cwd=repo_path)
        if code != 0:
            return MergeResult(merged=False, detail=out[:400])
        return MergeResult(merged=True, detail=out[:200] or "merged",
                           sha=await self._merge_sha(repo_path, head))

    async def _merge_sha(self, repo_path: str, head: str) -> str:
        code, out = await _run(self.gh_bin, "pr", "view", head, "--json", "mergeCommit",
                               cwd=repo_path, timeout=60)
        if code != 0:
            return ""
        try:
            return str((json.loads(out).get("mergeCommit") or {}).get("oid") or "")
        except (json.JSONDecodeError, AttributeError):
            return ""


_FAILED_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED",
                       "STARTUP_FAILURE", "STALE", "ERROR"}
_PENDING_STATES = {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "EXPECTED"}


def _check_name(check: dict[str, Any]) -> str:
    return str(check.get("name") or check.get("context") or "check")


def _check_failed(check: dict[str, Any]) -> bool:
    # CheckRun uses `conclusion`; the older StatusContext uses `state`.
    concl = str(check.get("conclusion") or "").upper()
    if concl:
        return concl in _FAILED_CONCLUSIONS
    return str(check.get("state") or "").upper() in {"FAILURE", "ERROR"}


def _check_pending(check: dict[str, Any]) -> bool:
    if _check_failed(check):
        return False
    concl = str(check.get("conclusion") or "").upper()
    status = str(check.get("status") or check.get("state") or "").upper()
    if concl:
        return False
    return not status or status in _PENDING_STATES


def _parse_pr_state(data: dict[str, Any]) -> PrState:
    checks = data.get("statusCheckRollup") or []
    failing = [_check_name(c) for c in checks if _check_failed(c)]
    pending = [c for c in checks if _check_pending(c)]
    reviews = data.get("latestReviews") or []
    approvals = sum(1 for r in reviews if str(r.get("state", "")).upper() == "APPROVED")
    decision = str(data.get("reviewDecision") or "").upper()
    changes = (decision == "CHANGES_REQUESTED"
               or any(str(r.get("state", "")).upper() == "CHANGES_REQUESTED"
                      for r in reviews))
    mergeable_raw = str(data.get("mergeable") or "UNKNOWN").upper()
    mergeable = {"MERGEABLE": True, "CONFLICTING": False}.get(mergeable_raw)
    return PrState(exists=True, url=data.get("url") or "",
                   state=str(data.get("state") or "unknown").lower(),
                   mergeable=mergeable, checks_total=len(checks),
                   checks_pending=len(pending), checks_failing=failing,
                   approvals=approvals, changes_requested=changes)


_THREADS_QUERY = """
query($owner:String!, $repo:String!, $branch:String!) {
  repository(owner:$owner, name:$repo) {
    pullRequests(headRefName:$branch, states:OPEN, first:1) {
      nodes {
        reviewThreads(first:100) {
          nodes {
            isResolved
            comments(first:20) {
              nodes { id url path line body author { login } }
            }
          }
        }
        reviews(first:50) {
          nodes { id url state body author { login } }
        }
      }
    }
  }
}
"""

_BOT_LOGINS = {"github-actions", "dependabot", "codecov", "sonarcloud", "coderabbitai"}


def _is_bot(login: str) -> bool:
    low = login.lower()
    if low.endswith("[bot]"):
        low = low[: -len("[bot]")]
        return True
    return low in _BOT_LOGINS


def _author(node: dict[str, Any]) -> str:
    author = node.get("author") or {}
    return str(author.get("login") or node.get("user", {}).get("login") or "unknown")


def _parse_threads(pr: dict[str, Any]) -> list[ReviewComment]:
    """One ReviewComment per thread — the first comment carries the request.

    Later replies in a thread are usually discussion about the same request; folding
    them into one item keeps a five-message argument from becoming five findings.
    """
    out: list[ReviewComment] = []
    for thread in ((pr.get("reviewThreads") or {}).get("nodes") or []):
        nodes = (thread.get("comments") or {}).get("nodes") or []
        if not nodes:
            continue
        first = nodes[0]
        login = _author(first)
        body = str(first.get("body") or "")
        if len(nodes) > 1:
            body += "\n\n(thread continues: " + " / ".join(
                f"{_author(n)}: {str(n.get('body') or '')[:120]}" for n in nodes[1:]) + ")"
        out.append(ReviewComment(
            id=str(first.get("id") or ""), author=login, body=body,
            file=str(first.get("path") or ""),
            line=first.get("line") if isinstance(first.get("line"), int) else None,
            is_bot=_is_bot(login), resolved=bool(thread.get("isResolved")),
            url=str(first.get("url") or "")))

    for review in ((pr.get("reviews") or {}).get("nodes") or []):
        body = str(review.get("body") or "").strip()
        if not body:
            continue  # an approval with no words is not feedback
        login = _author(review)
        out.append(ReviewComment(
            id=str(review.get("id") or ""), author=login, body=body,
            is_bot=_is_bot(login),
            resolved=str(review.get("state", "")).upper() == "APPROVED",
            url=str(review.get("url") or "")))
    return out


def _parse_rest_reviews(data: dict[str, Any]) -> list[ReviewComment]:
    """Fallback shape from `gh pr view --json reviews,comments`.

    No resolution information exists here, so everything is reported unresolved —
    the conservative direction: extra escalation rather than a missed objection.
    """
    out: list[ReviewComment] = []
    for review in data.get("reviews") or []:
        body = str(review.get("body") or "").strip()
        if not body:
            continue
        login = str(review.get("author", {}).get("login") or "unknown")
        out.append(ReviewComment(
            id=str(review.get("id") or ""), author=login, body=body,
            is_bot=_is_bot(login),
            resolved=str(review.get("state", "")).upper() == "APPROVED",
            url=str(review.get("url") or "")))
    for comment in data.get("comments") or []:
        body = str(comment.get("body") or "").strip()
        if not body:
            continue
        login = str(comment.get("author", {}).get("login") or "unknown")
        out.append(ReviewComment(id=str(comment.get("id") or ""), author=login,
                                 body=body, is_bot=_is_bot(login),
                                 url=str(comment.get("url") or "")))
    return out
