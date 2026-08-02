"""Control-plane tests: the supervisor reconciliation loop, end to end, seconds-fast."""

from __future__ import annotations

import asyncio
import json

import pytest

from shellmate.adapters.agents.mock import MockAgentAdapter
from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import EventKind
from shellmate.core.models import Budget, DesiredState, Project, Run, RunState, Task, TaskState
from shellmate.core.ports import Notification, PublishError
from shellmate.services.bus import EventBus
from shellmate.services.checkpoint import Checkpointer
from shellmate.services.notify import Notifier
from shellmate.services.quota import QuotaTracker
from shellmate.services.registry import AgentRegistry
from shellmate.services.scheduler import Scheduler
from shellmate.services.supervisor import Deps, RunSupervisor, SupervisorConfig
from shellmate.services.workspace import WorkspaceManager, run_git


class CaptureChannel:
    name = "capture"
    tier = "text"

    def __init__(self) -> None:
        self.notes: list[Notification] = []

    async def start(self, on_command) -> None:  # pragma: no cover
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def notify(self, note: Notification) -> None:
        self.notes.append(note)

    def kinds(self) -> list[str]:
        return [n.kind for n in self.notes]


@pytest.fixture
async def env(tmp_path):
    """Full control-plane wiring on a temp git project + temp store."""
    repo = tmp_path / "project"
    repo.mkdir()
    await run_git("init", "-q", cwd=str(repo))
    await run_git("symbolic-ref", "HEAD", "refs/heads/main", cwd=str(repo))
    await run_git("config", "user.name", "T", cwd=str(repo))
    await run_git("config", "user.email", "t@t", cwd=str(repo))
    (repo / "README.md").write_text("x\n")
    await run_git("add", "-A", cwd=str(repo))
    await run_git("commit", "-qm", "init", cwd=str(repo))

    store = SqliteStore(str(tmp_path / "sm.db"))
    await store.connect()
    await store.migrate()
    bus = EventBus(store)
    workspace = WorkspaceManager(str(tmp_path / "worktrees"))
    notifier = Notifier(bus)
    channel = CaptureChannel()
    notifier.add_channel(channel)
    registry = AgentRegistry()
    registry.register(MockAgentAdapter())
    cfg = SupervisorConfig(poll_interval_s=0.03, event_wait_timeout_s=0.5,
                           periodic_checkpoint_s=999, gate_timeout_s=30)
    deps = Deps(store=store, bus=bus, workspace=workspace,
                checkpointer=Checkpointer(store, workspace, bus),
                quota=QuotaTracker(store, bus, jitter_range_s=(0.0, 0.05)),
                notifier=notifier, registry=registry,
                transcripts_dir=str(tmp_path / "transcripts"), cfg=cfg)

    project = Project(name="p", path=str(repo), gates=[])
    await store.upsert_project(project)

    class Env:
        pass

    e = Env()
    e.store, e.bus, e.deps, e.project, e.channel, e.tmp = (store, bus, deps, project,
                                                           channel, tmp_path)
    yield e
    # Never close the store out from under a live supervisor: a leaked task would
    # otherwise surface as a confusing 'no active connection' in an unrelated test.
    leaked = [t for t in asyncio.all_tasks()
              if t is not asyncio.current_task() and not t.done()
              and (t.get_name() or "").startswith(("supervisor:", "scheduler"))]
    for t in leaked:
        t.cancel()
    if leaked:
        await asyncio.gather(*leaked, return_exceptions=True)
    await store.close()


def scenario_task(env, scenario, title="t", budget=None, priority=100) -> Task:
    t = Task(project_id=env.project.id, title=title,
             prompt=json.dumps({"scenario": scenario}), agent="mock", priority=priority)
    return t


async def submit_and_run(env, scenario, budget=None) -> tuple[Run, Task]:
    task = scenario_task(env, scenario)
    await env.store.add_task(task)
    run = Run(task_id=task.id, project_id=env.project.id, agent="mock",
              budget=budget or Budget())
    task.state = TaskState.RUNNING
    await env.store.update_task(task)
    await env.store.add_run(run)
    sup = RunSupervisor(run.id, env.deps)
    await asyncio.wait_for(sup.run_loop(), timeout=15)
    return await env.store.get_run(run.id), await env.store.get_task(task.id)


async def wait_run_state(store, run_id, states, timeout=10.0, cleanup: asyncio.Task = None):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        run = await store.get_run(run_id)
        if run and run.state in states:
            return run
        await asyncio.sleep(0.02)
    if cleanup is not None:  # don't leak the supervisor into other tests on failure
        cleanup.cancel()
        try:
            await cleanup
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    raise AssertionError(f"run {run_id} never reached {states}")


async def wait_until(predicate, timeout=5.0, what="condition"):
    """Poll a sync predicate. State is persisted a beat before its side effects
    (notifications) land, so tests must wait for the effect, not the state."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    raise AssertionError(f"{what} never became true")


async def states_seen(store, run_id) -> list[str]:
    evs = await store.tail_events(500, run_id=run_id)
    return [e.data["to"] for e in evs if e.kind == EventKind.RUN_STATE]


async def test_happy_path_completes_with_checkpoint_and_notifications(env):
    run, task = await submit_and_run(env, [
        {"output": "working"},
        {"write": {"path": "feature.txt", "content": "the agent's work\n"}},
        {"usage": {"tokens_in": 10, "tokens_out": 20, "cost_usd": 0.02}},
        {"done": "did it"},
    ])
    assert run.state is RunState.COMPLETED
    assert task.state is TaskState.COMPLETED
    assert run.usage.cost_usd == pytest.approx(0.02)
    assert (await env.store.latest_checkpoint(run.id)).reason == "final"
    assert "done" in env.channel.kinds() and "info" in env.channel.kinds()
    # ledger was committed on the run branch
    log = await run_git("log", "--oneline", cwd=run.worktree_path)
    assert "checkpoint (final)" in log
    tracked = await run_git("ls-tree", "-r", "--name-only", "HEAD", cwd=run.worktree_path)
    assert "feature.txt" in tracked and ".shellmate" not in tracked


async def test_quota_cycle_waits_and_auto_resumes(env):
    run, task = await submit_and_run(env, [
        {"output": "part 1"},
        {"limit": {"reset_in": 0.3, "window": "5h"}},
        {"output": "part 2"},
        {"done": "finished after resume"},
    ])
    assert run.state is RunState.COMPLETED
    seen = await states_seen(env.store, run.id)
    for expected in ("WAITING_QUOTA", "RESUMING", "FINALIZING", "COMPLETED"):
        assert expected in seen
    assert seen.index("WAITING_QUOTA") < seen.index("RESUMING")
    obs = await env.store.latest_quota_observation("mock")
    assert obs is not None and obs.reset_at is not None
    kinds = env.channel.kinds()
    assert "wait" in kinds and "resume" in kinds and "done" in kinds
    ckpts_reasons = (await env.store.latest_checkpoint(run.id)).reason
    assert ckpts_reasons == "final"  # last one; quota checkpoint existed earlier


async def test_question_waits_for_answer_then_finishes(env):
    task = scenario_task(env, [
        {"output": "thinking"},
        {"question": "Which database?"},
        {"output": "using the answer"},
        {"done": "ok"},
    ])
    await env.store.add_task(task)
    run = Run(task_id=task.id, project_id=env.project.id, agent="mock")
    task.state = TaskState.RUNNING
    await env.store.update_task(task)
    await env.store.add_run(run)
    sup_task = asyncio.create_task(RunSupervisor(run.id, env.deps).run_loop())

    waiting = await wait_run_state(env.store, run.id, {RunState.WAITING_INPUT},
                                   cleanup=sup_task)
    assert waiting.pending_question == "Which database?"
    await wait_until(lambda: "question" in env.channel.kinds(),
                     what="question notification")

    fresh = await env.store.get_run(run.id)
    fresh.answer = "sqlite"
    await env.store.update_run(fresh)

    await asyncio.wait_for(sup_task, timeout=10)
    final = await env.store.get_run(run.id)
    assert final.state is RunState.COMPLETED
    assert final.pending_question is None and final.answer is None


async def test_budget_exceeded_fails_without_retry(env):
    run, task = await submit_and_run(env, [
        {"usage": {"cost_usd": 5.0}},
        {"output": "should never continue"},
        {"done": "nope"},
    ], budget=Budget(max_cost_usd=1.0))
    assert run.state is RunState.FAILED
    assert task.state is TaskState.FAILED
    assert "budget" in (run.error or "")
    assert run.attempt == 1  # budget failures are not retried
    assert "fail" in env.channel.kinds()


async def test_auth_failure_fails_fast_with_a_remedy(env):
    """Real-world regression: an expired login was retried, wasting an attempt.

    Nothing about retrying fixes an expired OAuth session — fail once, tell the
    human exactly what to do.
    """
    run, task = await submit_and_run(env, [
        {"error": "authentication_failed",
         "message": "Failed to authenticate: OAuth session expired"},
        {"output": "must never be reached"},
        {"done": "must never happen"},
    ])
    assert run.state is RunState.FAILED
    assert run.attempt == 1  # not retried
    assert "claude login" in (run.error or "")
    fail_notes = [n.text for n in env.channel.notes if n.kind == "fail"]
    assert fail_notes and "claude login" in fail_notes[0]


async def test_transient_error_retries_and_recovers(env):
    run, task = await submit_and_run(env, [
        {"error": "flaky_tool", "message": "transient explosion"},
        {"output": "second attempt goes fine"},
        {"done": "recovered"},
    ])
    assert run.state is RunState.COMPLETED
    assert run.attempt == 2
    seen = await states_seen(env.store, run.id)
    assert "FAILED" in seen and "QUEUED" in seen  # retry went through the FSM edges


async def test_gate_failure_feeds_back_then_passes(env):
    marker = env.tmp / "gate_marker"
    env.project.gates = [f"test -f {marker} || {{ touch {marker}; false; }}"]
    await env.store.upsert_project(env.project)
    run, task = await submit_and_run(env, [
        {"output": "work"},
        {"done": "first"},
        {"output": "fixing per gate feedback"},
        {"done": "second"},
    ])
    assert run.state is RunState.COMPLETED
    assert run.gate_retries == 1
    seen = await states_seen(env.store, run.id)
    assert seen.count("FINALIZING") >= 2  # failed gates looped back through RUNNING


async def test_publish_runs_after_gates_and_completes_with_pr(env):
    from shellmate.services.publish import Publisher
    from tests.test_publish import FakeProvider

    provider = FakeProvider()
    env.deps.publisher = Publisher(env.store, env.bus, provider)
    env.project.publish = True
    await env.store.upsert_project(env.project)

    run, task = await submit_and_run(env, [
        {"write": {"path": "feature.txt", "content": "work\n"}},
        {"done": "done"},
    ])
    assert run.state is RunState.COMPLETED
    assert run.pr_url and run.published_branch.startswith("agent/")
    assert len(provider.pushes) == 1
    seen = await states_seen(env.store, run.id)
    assert "PUBLISHING" in seen and seen[-1] == "COMPLETED"
    assert any("published" in n.text for n in env.channel.notes)


async def test_publish_not_attempted_when_project_opts_out(env):
    from shellmate.services.publish import Publisher
    from tests.test_publish import FakeProvider

    provider = FakeProvider()
    env.deps.publisher = Publisher(env.store, env.bus, provider)  # project.publish stays False

    run, task = await submit_and_run(env, [{"write": {"path": "f.txt", "content": "x"}},
                                           {"done": "done"}])
    assert run.state is RunState.COMPLETED
    assert provider.pushes == [] and run.pr_url is None
    assert "PUBLISHING" not in await states_seen(env.store, run.id)


async def test_transient_publish_failure_retries_then_fails_with_work_safe(env):
    """Network flakiness retries; exhaustion fails loudly but says where the work is."""
    from shellmate.services.publish import Publisher
    from tests.test_publish import FakeProvider

    provider = FakeProvider(push_error=PublishError("Could not resolve host: github.com",
                                                    error_class="push_failed"))
    env.deps.publisher = Publisher(env.store, env.bus, provider)
    env.project.publish = True
    await env.store.upsert_project(env.project)

    run, task = await submit_and_run(env, [{"write": {"path": "f.txt", "content": "x"}},
                                           {"done": "done"}],
                                     budget=Budget(max_publish_attempts=2))
    assert run.state is RunState.FAILED
    assert run.publish_attempts == 2                    # retried, then gave up
    assert "committed on local branch" in run.error     # the work is not lost
    events = await env.store.tail_events(200, run_id=run.id)
    assert sum(1 for e in events if e.kind == EventKind.PUBLISH_FAILED) == 2


async def test_fatal_publish_failure_does_not_retry(env):
    from shellmate.services.publish import Publisher
    from tests.test_publish import FakeProvider

    provider = FakeProvider(available=False, why="run `gh auth login`")
    env.deps.publisher = Publisher(env.store, env.bus, provider)
    env.project.publish = True
    await env.store.upsert_project(env.project)

    run, task = await submit_and_run(env, [{"write": {"path": "f.txt", "content": "x"}},
                                           {"done": "done"}])
    assert run.state is RunState.FAILED
    assert run.publish_attempts == 1                    # fatal: one attempt only
    assert "gh auth login" in run.error


async def test_cancel_during_quota_wait(env):
    task = scenario_task(env, [{"output": "w"}, {"limit": {"reset_in": 30}}])
    await env.store.add_task(task)
    run = Run(task_id=task.id, project_id=env.project.id, agent="mock")
    task.state = TaskState.RUNNING
    await env.store.update_task(task)
    await env.store.add_run(run)
    sup_task = asyncio.create_task(RunSupervisor(run.id, env.deps).run_loop())

    await wait_run_state(env.store, run.id, {RunState.WAITING_QUOTA}, cleanup=sup_task)
    fresh = await env.store.get_run(run.id)
    fresh.desired_state = DesiredState.CANCELLED
    await env.store.update_run(fresh)

    await asyncio.wait_for(sup_task, timeout=10)
    final = await env.store.get_run(run.id)
    assert final.state is RunState.CANCELLED
    assert (await env.store.get_task(task.id)).state is TaskState.CANCELLED


async def test_scheduler_dispatches_by_priority_and_respects_capacity(env):
    urgent = scenario_task(env, [{"done": "u"}], title="urgent", priority=1)
    normal = scenario_task(env, [{"done": "n"}], title="normal", priority=100)
    await env.store.add_task(normal)
    await env.store.add_task(urgent)
    sched = Scheduler(env.deps, max_concurrent=1, tick_s=0.02)
    n = await sched.dispatch_once()
    assert n == 1  # capacity 1: only the urgent one dispatched
    first_run = (await env.store.list_runs())[0]
    assert (await env.store.get_task(first_run.task_id)).title == "urgent"
    await sched.wait_idle()
    await sched.dispatch_once()
    await sched.wait_idle()
    tasks = await env.store.list_tasks()
    assert all(t.state is TaskState.COMPLETED for t in tasks)


async def test_adoption_resumes_interrupted_run(env):
    """Simulated daemon crash: run persisted mid-flight, new scheduler adopts it."""
    task = scenario_task(env, [
        {"output": "before crash"},
        {"limit": {"reset_in": 0.2}},
        {"output": "after adoption"},
        {"done": "survived the crash"},
    ])
    await env.store.add_task(task)
    run = Run(task_id=task.id, project_id=env.project.id, agent="mock")
    task.state = TaskState.RUNNING
    await env.store.update_task(task)
    await env.store.add_run(run)
    sup_task = asyncio.create_task(RunSupervisor(run.id, env.deps).run_loop())
    await wait_run_state(env.store, run.id, {RunState.WAITING_QUOTA})

    # "crash": kill the supervisor without any cleanup
    sup_task.cancel()
    try:
        await sup_task
    except asyncio.CancelledError:
        pass

    # "restart": a fresh scheduler adopts everything in flight
    sched = Scheduler(env.deps, max_concurrent=2, tick_s=0.02)
    adopted = await sched.adopt_all()
    assert adopted == 1
    await sched.wait_idle()
    final = await env.store.get_run(run.id)
    assert final.state is RunState.COMPLETED
    seen = await states_seen(env.store, run.id)
    assert "ADOPTING" in seen
