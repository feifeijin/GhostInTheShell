"""v0.3: the approval gate, and where it deliberately is not.

Two design claims are under test:

1. **The gate is on publishing, and only on publishing.** Everything before it is
   reversible — a private worktree on a branch nobody else can see, undone by
   `git branch -D`. Pushing is the first act with a consequence on someone else's
   machine. Gating anything earlier produces the failure mode that kills approval
   systems: so many prompts that the human approves reflexively.
2. **Denial is not a failure.** The run completes, the branch stays, and the
   operator has exactly what they had before minus a push they did not want.
   Recording it as FAILED would be a lie that pollutes every metric.
"""

from __future__ import annotations

import asyncio

import pytest
from typer.testing import CliRunner

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.cli.main import app
from shellmate.core import fsm
from shellmate.core.models import Project, Run, RunState, Task, TaskState
from shellmate.core.ports import Notification
from shellmate.services.approval import DENIED, GRANTED, ApprovalService
from shellmate.services.bus import EventBus
from shellmate.services.notify import Notifier

runner = CliRunner()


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
    store = SqliteStore(str(tmp_path / "ap.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(tmp_path), publish=True,
                      require_approval=True)
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="Add rate limiting", prompt="do it")
    await store.add_task(task)

    channel = Recorder()
    notifier = Notifier(EventBus(store))
    notifier.add_channel(channel)
    service = ApprovalService(store, EventBus(store), notifier)

    async def waiting_run(**kw) -> Run:
        base = dict(task_id=task.id, project_id=project.id, agent="mock",
                    state=RunState.WAITING_APPROVAL, branch="shellmate/run_x")
        base.update(kw)
        run = Run(**base)
        await store.add_run(run)
        return run

    yield store, project, task, service, channel, waiting_run
    await store.close()


# ── the FSM allows both outcomes ────────────────────────────────────────────
def test_approval_can_lead_to_publishing_or_to_completion():
    assert fsm.can(RunState.FINALIZING, RunState.WAITING_APPROVAL)
    assert fsm.can(RunState.WAITING_APPROVAL, RunState.PUBLISHING)
    assert fsm.can(RunState.WAITING_APPROVAL, RunState.COMPLETED)
    # denial must not be reachable as a failure
    assert not fsm.can(RunState.WAITING_APPROVAL, RunState.FAILED)


def test_waiting_for_approval_holds_no_work_slot():
    """Like a quota wait: a run parked overnight must not stop the others."""
    from shellmate.services.scheduler import WORKING_STATES
    assert RunState.WAITING_APPROVAL not in WORKING_STATES
    assert RunState.WAITING_APPROVAL in fsm.WAIT_STATES


# ── requesting ──────────────────────────────────────────────────────────────
async def test_the_request_says_what_is_being_decided(env):
    _, project, task, service, channel, waiting_run = env
    run = await waiting_run()
    run.usage.add(tokens_in=9000, tokens_out=3400, cost_usd=1.6)

    await service.request(run, task, project, gate_summary="all 2 gates passed")

    text = channel.sent[0].text
    assert "Add rate limiting" in text
    assert "ready to push to origin" in text
    assert "shellmate/run_x" in text
    assert "12.4k tokens" in text              # tokens lead, per the friction pass
    assert "all 2 gates passed" in text
    assert f"shellmate approve {run.id}" in text
    assert f"shellmate deny {run.id}" in text


async def test_the_request_is_recorded_as_an_intervention(env):
    store, project, task, service, _, waiting_run = env
    await service.request(await waiting_run(), task, project)
    events = await store.tail_events(10)
    required = [e for e in events if e.kind == "human.intervention.required"]
    assert required and required[0].data["reason"] == "policy_block"


async def test_approval_is_only_asked_for_when_the_project_asked(env):
    _, project, _, service, _, _ = env
    assert service.required_for(project) is True
    project.require_approval = False
    assert service.required_for(project) is False
    assert service.required_for(None) is False


# ── deciding ────────────────────────────────────────────────────────────────
async def test_granting_records_the_decision(env):
    store, _, _, service, _, waiting_run = env
    run = await service.decide(await waiting_run(), True, "looks fine", by="cli")
    assert run.approval == GRANTED
    saved = await store.get_run(run.id)
    assert saved.approval == GRANTED and saved.approval_note == "looks fine"


async def test_denying_records_the_reason_because_you_will_forget_it(env):
    store, _, _, service, _, waiting_run = env
    run = await service.decide(await waiting_run(), False, "wrong approach entirely")
    assert run.approval == DENIED
    assert (await store.get_run(run.id)).approval_note == "wrong approach entirely"


async def test_a_second_decision_changes_nothing(env):
    """Two taps on a phone must not become two decisions."""
    store, _, _, service, _, waiting_run = env
    run = await waiting_run()
    await service.decide(run, True)
    await service.decide(run, False, "changed my mind")
    assert (await store.get_run(run.id)).approval == GRANTED


async def test_deciding_about_a_run_that_is_not_waiting_is_refused(env):
    _, _, _, service, _, waiting_run = env
    run = await waiting_run(state=RunState.RUNNING)
    with pytest.raises(ValueError, match="not waiting for approval"):
        await service.decide(run, True)


async def test_the_decision_is_in_the_event_log(env):
    store, _, _, service, _, waiting_run = env
    await service.decide(await waiting_run(), False, "no", by="telegram:123")
    resolved = [e for e in await store.tail_events(10)
                if e.kind == "human.intervention.resolved"]
    assert resolved[0].data["approval"] == DENIED
    assert resolved[0].data["by"] == "telegram:123"


# ── the queue ───────────────────────────────────────────────────────────────
async def test_pending_lists_only_undecided_runs_oldest_first(env):
    store, _, _, service, _, waiting_run = env
    first = await waiting_run()
    second = await waiting_run()
    decided = await waiting_run()
    await service.decide(decided, True)

    pending = await service.pending()
    assert [p.run.id for p in pending] == [first.id, second.id]
    assert pending[0].title == "Add rate limiting"
    assert "Add rate limiting" in pending[0].summary()


async def test_an_empty_queue_is_the_normal_state(env):
    _, _, _, service, _, _ = env
    assert await service.pending() == []


async def test_a_run_can_be_found_by_id_suffix(env):
    _, _, _, service, _, waiting_run = env
    run = await waiting_run()
    assert (await service.find(run.id[-6:])).id == run.id
    with pytest.raises(ValueError, match="no run waiting"):
        await service.find("nope")


# ── the CLI ─────────────────────────────────────────────────────────────────
def test_the_cli_approves_denies_and_lists(tmp_path):
    async def seed() -> tuple[str, str]:
        store = SqliteStore(str(tmp_path / "shellmate.db"))
        await store.connect()
        await store.migrate()
        project = Project(name="p", path=str(tmp_path), publish=True,
                          require_approval=True)
        await store.upsert_project(project)
        task = Task(project_id=project.id, title="Add rate limiting", prompt="x")
        await store.add_task(task)
        ids = []
        for _ in range(2):
            run = Run(task_id=task.id, project_id=project.id, agent="mock",
                      state=RunState.WAITING_APPROVAL, branch="shellmate/run_x")
            await store.add_run(run)
            ids.append(run.id)
        await store.close()
        return ids[0], ids[1]

    async def approval_of(run_id: str) -> str:
        store = SqliteStore(str(tmp_path / "shellmate.db"))
        await store.connect()
        value = (await store.get_run(run_id)).approval
        await store.close()
        return value

    yes, no = asyncio.run(seed())
    conf = tmp_path / "config.toml"
    conf.write_text(f'data_dir = "{tmp_path}"\n')

    listed = runner.invoke(app, ["-c", str(conf), "approvals"]).output
    assert yes in listed and no in listed and "Add rate limiting" in listed

    out = runner.invoke(app, ["-c", str(conf), "approve", yes]).output
    assert "approved" in out and "push shortly" in out

    out = runner.invoke(app, ["-c", str(conf), "deny", no, "--note", "not yet"]).output
    assert "denied" in out
    assert "still there" in out                  # the branch is not destroyed

    assert asyncio.run(approval_of(yes)) == GRANTED
    assert asyncio.run(approval_of(no)) == DENIED
    assert "nothing is waiting" in runner.invoke(
        app, ["-c", str(conf), "approvals"]).output


def test_approving_something_unknown_says_so_rather_than_failing(tmp_path):
    conf = tmp_path / "config.toml"
    conf.write_text(f'data_dir = "{tmp_path}"\n')
    out = runner.invoke(app, ["-c", str(conf), "approve", "run_nope"]).output
    assert "no run waiting for approval" in out


# ── the supervisor honours it ───────────────────────────────────────────────
async def test_a_denied_run_completes_rather_than_failing(tmp_path):
    """The operator declined a push. They still have the branch; nothing failed."""
    from shellmate.services.supervisor import RunSupervisor

    store = SqliteStore(str(tmp_path / "s.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(tmp_path), publish=True,
                      require_approval=True)
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="t", prompt="p",
                state=TaskState.RUNNING)
    await store.add_task(task)
    run = Run(task_id=task.id, project_id=project.id, agent="mock",
              state=RunState.WAITING_APPROVAL, branch="shellmate/run_x",
              approval=DENIED, approval_note="wrong approach")
    await store.add_run(run)

    deps = _deps(store, tmp_path)
    supervisor = RunSupervisor(run.id, deps)
    await supervisor._handle_waiting(run, task, None)

    saved = await store.get_run(run.id)
    assert saved.state is RunState.COMPLETED
    assert (await store.get_task(task.id)).state is TaskState.COMPLETED
    assert saved.branch == "shellmate/run_x"       # nothing destroyed
    await store.close()


async def test_an_approved_run_goes_on_to_publish(tmp_path):
    from shellmate.services.supervisor import RunSupervisor

    store = SqliteStore(str(tmp_path / "s2.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(tmp_path), publish=True)
    await store.upsert_project(project)
    task = Task(project_id=project.id, title="t", prompt="p")
    await store.add_task(task)
    run = Run(task_id=task.id, project_id=project.id, agent="mock",
              state=RunState.WAITING_APPROVAL, approval=GRANTED)
    await store.add_run(run)

    supervisor = RunSupervisor(run.id, _deps(store, tmp_path))
    await supervisor._handle_waiting(run, task, None)

    assert (await store.get_run(run.id)).state is RunState.PUBLISHING
    await store.close()


def _deps(store, tmp_path):
    from shellmate.services.checkpoint import Checkpointer
    from shellmate.services.quota import QuotaTracker
    from shellmate.services.registry import AgentRegistry
    from shellmate.services.supervisor import Deps, SupervisorConfig
    from shellmate.services.workspace import WorkspaceManager

    bus = EventBus(store)
    workspace = WorkspaceManager(str(tmp_path / "wt"))
    return Deps(store=store, bus=bus, workspace=workspace,
                checkpointer=Checkpointer(store, workspace, bus),
                quota=QuotaTracker(store, bus), notifier=Notifier(bus),
                registry=AgentRegistry(), transcripts_dir=str(tmp_path / "tr"),
                cfg=SupervisorConfig(poll_interval_s=0.01),
                approvals=ApprovalService(store, bus))
