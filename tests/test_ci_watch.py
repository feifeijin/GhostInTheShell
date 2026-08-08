"""v0.3: a red build becomes a follow-up task on the same branch.

The design being tested is a refusal to build a second pipeline. A CI failure does
not get bespoke handling — it becomes an ordinary Task with `base_ref` set, and the
existing machinery (dispatch, worktree, quota waiting, gates, re-publish to the same
PR) carries it the rest of the way.

The bounds matter more than the happy path. An unattended loop that spends a quota
window per attempt needs to stop, and these tests pin all three ways it stops.
"""

from __future__ import annotations

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import Project, Run, RunState, Task
from shellmate.core.ports import Notification, PrState
from shellmate.services.bus import EventBus
from shellmate.services.ci_watch import CiWatcher
from shellmate.services.notify import Notifier


class FakeHost:
    name = "fake"

    def __init__(self, state: PrState | None = None):
        self.state = state or PrState(exists=True, state="open", url="pr/1",
                                      checks_total=3, checks_failing=["unit-tests"])
        self.asked: list[str] = []

    async def pr_state(self, repo_path, head):
        self.asked.append(head)
        return self.state


class Recorder:
    name, tier = "recorder", "text"

    def __init__(self):
        self.sent: list[Notification] = []

    async def start(self, on_command):
        return None

    async def stop(self):
        return None

    async def notify(self, note):
        self.sent.append(note)


@pytest.fixture
async def env(tmp_path):
    store = SqliteStore(str(tmp_path / "ci.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(tmp_path), publish=True, ci_watch=True)
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="original", prompt="do the thing")
    await store.add_task(task)

    bus = EventBus(store)
    channel = Recorder()
    notifier = Notifier(bus)
    notifier.add_channel(channel)
    host = FakeHost()

    async def make_run(**kw) -> Run:
        base = dict(task_id=task.id, project_id=project.id, agent="mock",
                    state=RunState.COMPLETED, branch="shellmate/run_x",
                    published_branch="agent/fix-the-thing",
                    pr_url="https://github.com/a/b/pull/7")
        base.update(kw)
        run = Run(**base)
        await store.add_run(run)
        return run

    yield store, project, host, notifier, channel, make_run
    await store.close()


def watcher(store, host, notifier, **kw) -> CiWatcher:
    return CiWatcher(store, EventBus(store), host, notifier, **kw)


# ── what gets watched ───────────────────────────────────────────────────────
async def test_only_published_finished_standalone_runs_are_watched(env):
    store, _, host, notifier, _, make_run = env
    watched = await make_run()
    await make_run(state=RunState.RUNNING)                      # not finished
    await make_run(pr_url=None, published_branch=None)          # never published
    await make_run(task_execution_id="tx_1")                    # Scrum owns its PR

    assert [r.id for r in await watcher(store, host, notifier).watched()] == [watched.id]


async def test_a_scrum_run_is_left_to_its_coordinator(env):
    """Two systems polling one pull request would fight over it."""
    store, _, host, notifier, _, make_run = env
    await make_run(task_execution_id="tx_1")
    assert await watcher(store, host, notifier).watched() == []


async def test_a_project_without_ci_watch_is_never_polled(env):
    store, project, host, notifier, _, make_run = env
    project.ci_watch = False
    await store.upsert_project(project)
    await make_run()

    assert await watcher(store, host, notifier).tick() == []
    assert host.asked == []                                     # not even an API call


# ── red builds ──────────────────────────────────────────────────────────────
async def test_a_red_build_queues_a_fix_on_the_same_branch(env):
    store, project, host, notifier, _, make_run = env
    run = await make_run()

    outcome = await watcher(store, host, notifier).check(run, project)
    assert outcome.action == "fix"

    fixes = [t for t in await store.list_tasks() if t.title.startswith("Fix CI")]
    assert len(fixes) == 1
    fix = fixes[0]
    assert fix.base_ref == run.published_branch      # lands on the PR that is red
    assert fix.priority == 10                        # ahead of new work
    assert "unit-tests" in fix.prompt
    assert run.pr_url in fix.prompt


async def test_the_fixing_agent_is_pointed_at_the_logs_not_given_a_guess(env):
    store, project, host, notifier, _, make_run = env
    run = await make_run()
    await watcher(store, host, notifier).check(run, project)

    prompt = next(t for t in await store.list_tasks()
                  if t.title.startswith("Fix CI")).prompt
    assert "do not guess at the cause from the check names alone" in prompt
    assert "read the ci configuration" in prompt.lower()
    # and it is told to stop rather than paper over something it cannot fix
    assert "say so in the ledger and stop" in prompt


async def test_the_attempt_is_recorded_on_the_run(env):
    store, project, host, notifier, _, make_run = env
    run = await make_run()
    await watcher(store, host, notifier).check(run, project)

    saved = await store.get_run(run.id)
    assert saved.ci_fix_attempts == 1
    assert saved.ci_last_state == "unit-tests"


async def test_the_operator_is_told_which_checks_failed(env):
    store, project, host, notifier, channel, make_run = env
    await watcher(store, host, notifier).check(await make_run(), project)
    text = channel.sent[0].text
    assert "unit-tests" in text and "attempt 1/2" in text
    assert "pull/7" in text


# ── the three bounds ────────────────────────────────────────────────────────
async def test_the_same_failures_twice_does_not_queue_a_second_fix(env):
    """If the last fix did not work, trying again with the same information will
    not work either."""
    store, project, host, notifier, _, make_run = env
    run = await make_run()
    w = watcher(store, host, notifier)

    assert (await w.check(run, project)).action == "fix"
    second = await w.check(await store.get_run(run.id), project)
    assert second.action == "wait"
    assert second.detail == "same failures as the last attempt"
    assert len([t for t in await store.list_tasks() if "Fix CI" in t.title]) == 1


async def test_a_different_failure_does_queue_another_fix(env):
    store, project, host, notifier, _, make_run = env
    run = await make_run()
    w = watcher(store, host, notifier)
    await w.check(run, project)

    host.state = PrState(exists=True, state="open", url="pr/1", checks_total=3,
                         checks_failing=["lint"])
    assert (await w.check(await store.get_run(run.id), project)).action == "fix"
    assert len([t for t in await store.list_tasks() if "Fix CI" in t.title]) == 2


async def test_attempts_are_bounded_and_then_it_asks_for_help(env):
    store, project, host, notifier, channel, make_run = env
    run = await make_run(ci_fix_attempts=2)

    outcome = await watcher(store, host, notifier).check(run, project)
    assert outcome.action == "exhausted"
    assert "after 2 fix attempts" in outcome.detail
    assert [t for t in await store.list_tasks() if "Fix CI" in t.title] == []

    events = await store.tail_events(20)
    assert any(e.kind == "human.intervention.required" for e in events)
    assert "needs you" in channel.sent[-1].text


# ── quiet cases ─────────────────────────────────────────────────────────────
async def test_a_green_build_is_announced_once_and_then_left_alone(env):
    store, project, host, notifier, channel, make_run = env
    host.state = PrState(exists=True, state="open", url="pr/1", checks_total=3)
    run = await make_run()
    w = watcher(store, host, notifier)

    assert (await w.check(run, project)).action == "green"
    assert "CI is green" in channel.sent[0].text

    await w.check(await store.get_run(run.id), project)
    assert len(channel.sent) == 1                   # not once per poll


async def test_pending_checks_wait_rather_than_guessing(env):
    store, project, host, notifier, _, make_run = env
    host.state = PrState(exists=True, state="open", checks_total=3, checks_pending=2)
    assert (await watcher(store, host, notifier)
            .check(await make_run(), project)).action == "wait"


async def test_a_repository_with_no_ci_is_not_a_failure(env):
    store, project, host, notifier, _, make_run = env
    host.state = PrState(exists=True, state="open", checks_total=0)
    outcome = await watcher(store, host, notifier).check(await make_run(), project)
    assert outcome.action == "wait" and "no CI configured" in outcome.detail


async def test_a_merged_pr_stops_being_watched(env):
    store, project, host, notifier, _, make_run = env
    host.state = PrState(exists=True, state="merged", url="pr/1")
    run = await make_run()
    assert (await watcher(store, host, notifier).check(run, project)).action == "skip"
    assert (await store.get_run(run.id)).ci_last_state == "closed"


async def test_without_a_vcs_provider_the_tick_does_nothing(env):
    store, _, _, notifier, _, make_run = env
    await make_run()
    assert await CiWatcher(store, EventBus(store), None, notifier).tick() == []


async def test_one_broken_pr_does_not_stop_the_sweep(env):
    store, project, host, notifier, _, make_run = env
    await make_run()
    await make_run(published_branch="another")

    calls = {"n": 0}
    original = host.pr_state

    async def flaky(repo_path, head):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the code host is having a day")
        return await original(repo_path, head)

    host.pr_state = flaky
    outcomes = await watcher(store, host, notifier).tick()
    assert len(outcomes) == 1                       # the second run was still checked
