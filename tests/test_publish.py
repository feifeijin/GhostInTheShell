"""Publish service: slugs, ledger-derived PR bodies, idempotency, failure classes."""

from __future__ import annotations

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.adapters.vcs.github import _is_fatal
from shellmate.core.events import EventKind
from shellmate.core.models import Project, Run, Task
from shellmate.core.ports import PublishError, PublishResult
from shellmate.services.bus import EventBus
from shellmate.services.publish import (
    Publisher,
    branch_name_for,
    pr_body_for,
    slugify,
)


class FakeProvider:
    """In-memory VcsProvider: records calls, simulates an existing-PR remote."""

    name = "fake"

    def __init__(self, *, available=True, why="ok", push_error=None, pr_error=None,
                 existing_pr=None):
        self._available = (available, why)
        self.push_error = push_error
        self.pr_error = pr_error
        self.existing_pr = existing_pr
        self.pushes: list[dict] = []
        self.prs: list[dict] = []

    async def available(self):
        return self._available

    async def push(self, repo_path, local_branch, remote_branch, remote="origin",
                   force=False):
        if self.push_error:
            raise self.push_error
        self.pushes.append({"repo": repo_path, "local": local_branch,
                            "remote_branch": remote_branch, "remote": remote,
                            "force": force})

    async def open_or_update_pr(self, repo_path, head, base, title, body):
        if self.pr_error:
            raise self.pr_error
        self.prs.append({"head": head, "base": base, "title": title, "body": body})
        if self.existing_pr:
            return PublishResult(branch=head, pr_url=self.existing_pr, created=False,
                                 detail="updated existing pull request")
        url = f"https://github.com/acme/app/pull/{len(self.prs)}"
        self.existing_pr = url
        return PublishResult(branch=head, pr_url=url, created=True, detail="opened")

    async def pr_status(self, repo_path, head):
        return {"available": True, "failing": [], "pending": 0}


@pytest.fixture
async def ctx(tmp_path):
    store = SqliteStore(str(tmp_path / "p.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="app", path=str(tmp_path), publish=True, gates=["pytest -q"])
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="Add rate limiting to scraper",
                prompt="Add a token bucket")
    await store.add_task(task)
    run = Run(task_id=task.id, project_id=project.id, agent="claude-code",
              branch="shellmate/run_abc123def", worktree_path=str(tmp_path))
    run.usage.add(tokens_in=4000, tokens_out=1200, cost_usd=1.6)
    await store.add_run(run)
    yield store, project, task, run
    await store.close()


# -- naming ------------------------------------------------------------------
def test_slug_is_human_readable_and_bounded():
    assert slugify("Add rate limiting to scraper") == "add-rate-limiting-to-scraper"
    assert slugify("  Fix   BUG #42!! ") == "fix-bug-42"
    assert slugify("") == "task"
    assert len(slugify("x" * 200)) <= 48


def test_branch_name_readable_but_unique():
    task = Task(project_id="p", title="Add rate limiting", prompt="x")
    r1 = Run(task_id=task.id, project_id="p", agent="a")
    r2 = Run(task_id=task.id, project_id="p", agent="a")
    b1, b2 = branch_name_for(task, r1), branch_name_for(task, r2)
    assert b1.startswith("agent/add-rate-limiting-")
    assert b1 != b2  # same title, different runs -> no collision


# -- PR body -----------------------------------------------------------------
def test_pr_body_is_the_ledger_plus_provenance():
    project = Project(name="app", path="/tmp", gates=["pytest -q"])
    task = Task(project_id=project.id, title="T", prompt="the goal")
    run = Run(task_id=task.id, project_id=project.id, agent="claude-code",
              branch="shellmate/run_x")
    run.usage.add(tokens_in=1000, tokens_out=500, cost_usd=0.42)
    body = pr_body_for(run, task, project, "## Goal\n\nthe goal\n\n## Plan\n\n- step",
                       gate_summary="all 1 gates passed")
    assert "## Plan" in body                      # the ledger carries the reasoning
    assert "written by an AI agent" in body       # reviewer warning
    assert "all 1 gates passed" in body
    assert "1,500 tokens" in body and "0.42" in body
    assert "quota, not billed" in body            # honest about subscription cost


def test_pr_body_falls_back_to_task_prompt_without_a_ledger():
    project = Project(name="app", path="/tmp")
    task = Task(project_id=project.id, title="T", prompt="do the thing")
    run = Run(task_id=task.id, project_id=project.id, agent="a")
    assert "do the thing" in pr_body_for(run, task, project, "")


# -- publishing --------------------------------------------------------------
async def test_publish_pushes_then_opens_pr_and_records_url(ctx):
    store, project, task, run = ctx
    bus = EventBus(store)
    provider = FakeProvider()
    result = await Publisher(store, bus, provider).publish(run, task, project,
                                                           gate_summary="all gates passed")
    assert result.created and result.pr_url.endswith("/pull/1")
    assert provider.pushes[0]["local"] == "shellmate/run_abc123def"
    assert provider.pushes[0]["remote_branch"].startswith("agent/add-rate-limiting")
    assert provider.pushes[0]["force"] is False   # first push is never forced

    saved = await store.get_run(run.id)
    assert saved.pr_url == result.pr_url
    assert saved.published_branch == provider.pushes[0]["remote_branch"]
    kinds = [e.kind for e in await store.tail_events(20, run_id=run.id)]
    assert EventKind.PUBLISHED in kinds


async def test_republish_is_idempotent_updates_not_duplicates(ctx):
    store, project, task, run = ctx
    provider = FakeProvider()
    pub = Publisher(store, EventBus(store), provider)
    first = await pub.publish(run, task, project)

    second = await pub.publish(await store.get_run(run.id), task, project)
    assert second.created is False                     # updated, not a second PR
    assert second.pr_url == first.pr_url
    assert len(provider.pushes) == 2
    assert provider.pushes[1]["force"] is True         # re-push to our own branch
    assert provider.pushes[1]["remote_branch"] == provider.pushes[0]["remote_branch"]


async def test_unavailable_provider_is_fatal_and_never_pushes(ctx):
    store, project, task, run = ctx
    provider = FakeProvider(available=False, why="run `gh auth login`")
    with pytest.raises(PublishError) as err:
        await Publisher(store, EventBus(store), provider).publish(run, task, project)
    assert err.value.fatal is True
    assert "gh auth login" in str(err.value)
    assert provider.pushes == []


async def test_enabled_for_requires_both_project_optin_and_provider(ctx):
    store, project, task, run = ctx
    assert Publisher(store, EventBus(store), FakeProvider()).enabled_for(project) is True
    assert Publisher(store, EventBus(store), None).enabled_for(project) is False
    project.publish = False
    assert Publisher(store, EventBus(store), FakeProvider()).enabled_for(project) is False


# -- provider-level failure classification -----------------------------------
def test_github_marks_unfixable_failures_fatal():
    assert _is_fatal("remote: Permission denied to user")
    assert _is_fatal("fatal: Authentication failed for 'https://github.com/...'")
    assert _is_fatal("To push to a protected branch you must...")
    assert _is_fatal("gh auth login is required")
    # transient conditions must stay retryable
    assert not _is_fatal("Could not resolve host: github.com")
    assert not _is_fatal("error: RPC failed; curl 56 recv failure")
