from __future__ import annotations

from datetime import timedelta

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import EventKind, PlatformEvent, utcnow
from shellmate.core.models import (
    Checkpoint,
    Project,
    QuotaObservation,
    Run,
    RunState,
    Task,
    TaskState,
)


@pytest.fixture
async def store(tmp_path):
    s = SqliteStore(str(tmp_path / "sm.db"))
    await s.connect()
    await s.migrate()
    yield s
    await s.close()


async def test_migrate_is_idempotent(store):
    cur = await store.db.execute("SELECT COUNT(*) AS c FROM schema_migrations")
    applied = (await cur.fetchone())["c"]
    assert applied >= 1
    await store.migrate()  # second run must apply nothing new
    cur = await store.db.execute("SELECT COUNT(*) AS c FROM schema_migrations")
    assert (await cur.fetchone())["c"] == applied


async def test_project_upsert_and_lookup_by_name_or_id(store):
    p = Project(name="resumespy", path="/srv/resumespy", gates=["pytest -q"],
                publish=True, remote="upstream", base_branch="develop")
    await store.upsert_project(p)
    assert (await store.get_project("resumespy")).id == p.id
    assert (await store.get_project(p.id)).gates == ["pytest -q"]
    back = await store.get_project("resumespy")
    assert back.publish is True and back.remote == "upstream"
    assert back.base_branch == "develop"
    p2 = Project(name="resumespy", path="/srv/new", gates=[])
    await store.upsert_project(p2)  # same name -> update path, keep single row
    assert len(await store.list_projects()) == 1
    assert (await store.get_project("resumespy")).path == "/srv/new"


async def test_task_queue_ordering(store):
    p = Project(name="p", path="/tmp/p")
    await store.upsert_project(p)
    old = Task(project_id=p.id, title="old-normal", prompt="x", priority=100)
    old.created_at = utcnow() - timedelta(minutes=5)
    urgent = Task(project_id=p.id, title="urgent", prompt="x", priority=10)
    newer = Task(project_id=p.id, title="new-normal", prompt="x", priority=100)
    for t in (newer, old, urgent):
        await store.add_task(t)
    first = await store.next_pending_task()
    assert first.title == "urgent"
    first.state = TaskState.RUNNING
    await store.update_task(first)
    assert (await store.next_pending_task()).title == "old-normal"  # FIFO within priority


async def test_run_round_trip_preserves_everything(store):
    p = Project(name="p", path="/tmp/p")
    await store.upsert_project(p)
    t = Task(project_id=p.id, title="t", prompt="x")
    await store.add_task(t)
    r = Run(task_id=t.id, project_id=p.id, agent="mock")
    r.usage.add(tokens_in=5, cost_usd=0.1)
    r.resume_at = utcnow() + timedelta(hours=5)
    await store.add_run(r)
    r.state = RunState.PREPARING
    r.session_id = "sess-42"
    r.session_resumable = True
    r.pending_question = "which db?"
    r.published_branch = "agent/add-caching"
    r.pr_url = "https://github.com/acme/app/pull/7"
    r.publish_attempts = 2
    await store.update_run(r)
    back = await store.get_run(r.id)
    assert back.published_branch == "agent/add-caching"
    assert back.pr_url.endswith("/pull/7") and back.publish_attempts == 2
    assert back.state is RunState.PREPARING
    assert back.session_id == "sess-42"
    assert back.session_resumable is True
    assert back.usage.cost_usd == pytest.approx(0.1)
    assert abs(back.resume_at - r.resume_at) < timedelta(seconds=1)
    assert back.pending_question == "which db?"


async def test_list_runs_filters_by_state(store):
    p = Project(name="p", path="/tmp/p")
    await store.upsert_project(p)
    t = Task(project_id=p.id, title="t", prompt="x")
    await store.add_task(t)
    r1 = Run(task_id=t.id, project_id=p.id, agent="mock", state=RunState.WAITING_QUOTA)
    r2 = Run(task_id=t.id, project_id=p.id, agent="mock", state=RunState.COMPLETED)
    await store.add_run(r1)
    await store.add_run(r2)
    waiting = await store.list_runs(states=[RunState.WAITING_QUOTA])
    assert [r.id for r in waiting] == [r1.id]
    assert len(await store.list_runs(task_id=t.id)) == 2


async def test_events_append_only_with_tail_and_filter(store):
    for i in range(5):
        await store.append_event(PlatformEvent(kind=EventKind.RUN_STATE, run_id="run_a",
                                               data={"i": i}))
    await store.append_event(PlatformEvent(kind=EventKind.TASK_CREATED, run_id="run_b"))
    tail = await store.tail_events(3)
    assert len(tail) == 3 and tail[-1].kind == EventKind.TASK_CREATED
    only_a = await store.tail_events(10, run_id="run_a")
    assert len(only_a) == 5
    assert [e.data["i"] for e in only_a] == [0, 1, 2, 3, 4]  # chronological
    assert all(isinstance(e.id, int) for e in only_a)


async def test_checkpoint_latest_wins(store):
    p = Project(name="p", path="/tmp/p")
    await store.upsert_project(p)
    t = Task(project_id=p.id, title="t", prompt="x")
    await store.add_task(t)
    r = Run(task_id=t.id, project_id=p.id, agent="mock")
    await store.add_run(r)
    c1 = Checkpoint(run_id=r.id, git_ref="aaa", reason="quota")
    c2 = Checkpoint(run_id=r.id, git_ref="bbb", reason="periodic")
    c2.ts = c1.ts + timedelta(seconds=10)
    await store.add_checkpoint(c1)
    await store.add_checkpoint(c2)
    assert (await store.latest_checkpoint(r.id)).git_ref == "bbb"
    assert await store.latest_checkpoint("nope") is None


async def test_quota_observation_latest(store):
    a = QuotaObservation(provider="anthropic", window="5h")
    b = QuotaObservation(provider="anthropic", window="weekly")
    b.observed_at = a.observed_at + timedelta(minutes=1)
    await store.add_quota_observation(a)
    await store.add_quota_observation(b)
    latest = await store.latest_quota_observation("anthropic")
    assert latest.window == "weekly"
    assert await store.latest_quota_observation("openai") is None
