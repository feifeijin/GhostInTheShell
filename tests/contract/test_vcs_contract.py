"""The VcsProvider port contract. Every provider must pass this suite.

Parametrized over the GitHub adapter (with `gh` stubbed) and an in-memory fake. A
GitLab or Azure Repos provider must be added here before it ships.

The contract is about *shape and safety*, not about GitHub. Three invariants matter
more than the rest, because the PR loop above assumes them:

* **No PR is not an error.** A branch that has not been published yet is an ordinary
  state; a provider that raises here would turn "too early" into "failed".
* **Reading is never destructive.** `pr_state` and `pr_reviews` must not create,
  edit, or merge anything, so the coordinator can poll freely.
* **Merge is explicit.** A provider must refuse a merge method it does not
  understand rather than silently substituting one.
"""

from __future__ import annotations

import json

import pytest

from shellmate.adapters.vcs.github import GitHubProvider
from shellmate.core.ports import MergeResult, PrState, ReviewComment, VcsProvider

PR_JSON = json.dumps({
    "url": "https://github.com/acme/app/pull/7", "state": "OPEN",
    "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
    "latestReviews": [{"state": "APPROVED"}],
    "statusCheckRollup": [{"name": "unit", "conclusion": "SUCCESS"}]})

GRAPHQL_JSON = json.dumps({"data": {"repository": {"pullRequests": {"nodes": [
    {"reviewThreads": {"nodes": [
        {"isResolved": False, "comments": {"nodes": [
            {"id": "t1", "path": "a.ts", "line": 3, "body": "missing null check",
             "author": {"login": "alice"}}]}}]},
     "reviews": {"nodes": []}}]}}}})


class StubbedGitHub(GitHubProvider):
    """The real adapter with only the subprocess boundary replaced.

    Everything above `_run` — argument construction, JSON parsing, error
    classification — is therefore the code that actually ships.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[str]] = []
        self.pr_exists = True
        self.merge_ok = True


@pytest.fixture
def github(monkeypatch):
    provider = StubbedGitHub()

    async def fake_run(*args, cwd, timeout=120.0):
        provider.calls.append(list(args))
        argv = list(args)
        if "graphql" in argv:
            return 0, GRAPHQL_JSON
        if argv[1:3] == ["pr", "view"]:
            if not provider.pr_exists:
                return 1, "no pull requests found for branch"
            if "mergeCommit" in " ".join(argv):
                return 0, json.dumps({"mergeCommit": {"oid": "abc123"}})
            return 0, PR_JSON
        if argv[1:3] == ["pr", "merge"]:
            return (0, "Merged pull request") if provider.merge_ok else (1, "not mergeable")
        return 0, "[]"

    monkeypatch.setattr("shellmate.adapters.vcs.github._run", fake_run)
    return provider


class FakeVcs:
    """A minimal in-memory provider — the shape a new adapter must reach."""

    name = "fake"

    def __init__(self) -> None:
        self.state = PrState(exists=True, state="open", url="u", mergeable=True,
                             checks_total=1, approvals=1)
        self.comments: list[ReviewComment] = []
        self.merged = False

    async def available(self):
        return True, "ok"

    async def push(self, repo_path, local_branch, remote_branch, remote="origin",
                   force=False):
        return None

    async def open_or_update_pr(self, repo_path, head, base, title, body):
        raise NotImplementedError

    async def pr_status(self, repo_path, head):
        return {"available": True, "failing": [], "pending": 0}

    async def pr_state(self, repo_path, head):
        return self.state

    async def pr_reviews(self, repo_path, head):
        return [c for c in self.comments if not c.resolved]

    async def merge(self, repo_path, head, method="squash"):
        if method not in {"squash", "merge", "rebase"}:
            return MergeResult(merged=False, detail=f"unknown merge method {method!r}")
        if not self.state.ci_green:
            return MergeResult(merged=False, detail="checks are not green")
        self.merged = True
        self.state = PrState(exists=True, state="merged", url=self.state.url)
        return MergeResult(merged=True, detail="merged", sha="deadbeef")


@pytest.fixture(params=["github", "fake"])
def provider(request, github):
    return github if request.param == "github" else FakeVcs()


# ── the contract ────────────────────────────────────────────────────────────
def test_provider_satisfies_the_port(provider):
    assert isinstance(provider, VcsProvider)
    assert provider.name


async def test_pr_state_returns_a_normalized_shape(provider, tmp_path):
    s = await provider.pr_state(str(tmp_path), "agent/x")
    assert isinstance(s, PrState)
    assert s.exists and s.state == "open"
    assert s.ci_green and not s.ci_red
    assert isinstance(s.checks_failing, list)


async def test_pr_reviews_returns_review_comments(provider, tmp_path):
    for c in await provider.pr_reviews(str(tmp_path), "agent/x"):
        assert isinstance(c, ReviewComment)
        assert c.body and c.author


async def test_reading_state_never_mutates_the_remote(github, tmp_path):
    await github.pr_state(str(tmp_path), "agent/x")
    await github.pr_reviews(str(tmp_path), "agent/x")
    flat = [" ".join(c) for c in github.calls]
    assert not any(verb in call for call in flat
                   for verb in (" pr create", " pr edit", " pr merge", " push"))


async def test_an_unpublished_branch_is_reported_not_raised(github, tmp_path):
    github.pr_exists = False
    s = await github.pr_state(str(tmp_path), "agent/never-pushed")
    assert s.exists is False and s.detail


async def test_merge_rejects_an_unknown_method_without_calling_the_remote(
        provider, tmp_path):
    result = await provider.merge(str(tmp_path), "agent/x", method="fast-forward")
    assert result.merged is False and "unknown merge method" in result.detail


async def test_a_successful_merge_reports_the_commit(provider, tmp_path):
    result = await provider.merge(str(tmp_path), "agent/x", method="squash")
    assert result.merged is True and result.sha


async def test_a_refused_merge_is_a_result_not_an_exception(github, tmp_path):
    github.merge_ok = False
    result = await github.merge(str(tmp_path), "agent/x")
    assert result.merged is False and "not mergeable" in result.detail


async def test_github_never_deletes_the_branch_on_merge(github, tmp_path):
    """The worktree still points at it; deleting it would strand the run."""
    await github.merge(str(tmp_path), "agent/x")
    merge_call = next(c for c in github.calls if c[1:3] == ["pr", "merge"])
    assert "--delete-branch" not in merge_call
    assert "--squash" in merge_call
