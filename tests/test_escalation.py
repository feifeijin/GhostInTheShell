"""Phase G: the Human Boundary — raising, resolving, and the guard that it holds.

The last test in this file is the important one. Everything else can be re-derived;
`test_no_code_path_sends_or_merges_on_a_humans_behalf_in_team_mode` is the promise
the product is built on, and it is written to fail loudly if a future change quietly
adds a way around it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from typer.testing import CliRunner

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.models import (
    EscalationReason,
    OperatingMode,
    Project,
    SprintExecution,
    TaskExecution,
    TaskExecutionState,
)
from shellmate.core.ports import Notification, PrState, ReviewComment
from shellmate.services import pr_loop
from shellmate.services.bus import EventBus
from shellmate.services.escalation import EscalationService, prompt_suffix
from shellmate.services.notify import Notifier

T = TaskExecutionState
runner = CliRunner()


class Recorder:
    """A channel that records instead of sending — the only kind a test should have."""

    name, tier = "recorder", "text"

    def __init__(self):
        self.sent: list[Notification] = []

    async def start(self, on_command):
        return None

    async def stop(self):
        return None

    async def notify(self, note: Notification) -> None:
        self.sent.append(note)


@pytest.fixture
async def env(tmp_path):
    store = SqliteStore(str(tmp_path / "g.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(tmp_path))
    await store.upsert_project(project)
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1", sprint_name="Sprint 31")
    await store.upsert_sprint_execution(sx)

    bus = EventBus(store)
    channel = Recorder()
    notifier = Notifier(bus)
    notifier.add_channel(channel)
    svc = EscalationService(store, bus, notifier)

    async def make_tx(state=T.IN_PROGRESS, **kw):
        tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                           provider="file", external_task_id="A",
                           title="Add the tools page", state=state,
                           branch="agent/sprint-31/a", **kw)
        await store.upsert_task_execution(tx)
        return tx

    yield store, svc, make_tx, channel, project
    await store.close()


# ── raising ─────────────────────────────────────────────────────────────────
async def test_raising_records_where_to_return_to(env):
    store, svc, make_tx, _, _ = env
    tx = await make_tx(T.IN_REVIEW)
    await svc.raise_for(tx, EscalationReason.AMBIGUOUS_REQUIREMENT, "what does 'fast' mean?")

    saved = await store.get_task_execution(tx.id)
    assert saved.state is T.NEEDS_HUMAN
    assert saved.state_before_escalation is T.IN_REVIEW
    assert saved.escalation_reason is EscalationReason.AMBIGUOUS_REQUIREMENT
    assert saved.escalated_at is not None


async def test_raising_twice_keeps_the_first_return_point(env):
    """Ticks repeat; the second must not overwrite where we came from with
    NEEDS_HUMAN, which would make the Task unresumable."""
    store, svc, make_tx, _, _ = env
    tx = await make_tx(T.IN_PROGRESS)
    await svc.raise_for(tx, EscalationReason.NEEDS_HUMAN_DECISION, "first")
    await svc.raise_for(tx, EscalationReason.NEEDS_HUMAN_DECISION, "second")

    saved = await store.get_task_execution(tx.id)
    assert saved.state_before_escalation is T.IN_PROGRESS
    assert saved.escalation_detail == "second"        # latest detail still wins


async def test_the_notification_says_what_is_needed_and_how_to_answer(env):
    _, svc, make_tx, channel, _ = env
    tx = await make_tx()
    await svc.raise_for(tx, EscalationReason.REVIEW_ITERATIONS_EXHAUSTED,
                        "3 rounds, still failing")

    text = channel.sent[0].text
    assert "Add the tools page" in text
    assert "review is not converging" in text          # plain language, not a code
    assert "agent/sprint-31/a" in text                 # where the work is
    assert f"needs-me resolve {tx.id}" in text         # what to type next


async def test_a_drafted_reply_is_shown_and_marked_unsent(env):
    _, svc, make_tx, channel, _ = env
    tx = await make_tx()
    await svc.raise_for(tx, EscalationReason.NEEDS_HUMAN_TO_HUMAN,
                        "bob asked about the migration",
                        draft="Draft reply (review before sending): we kept it separate.",
                        mode=OperatingMode.TEAM)
    assert "not sent" in channel.sent[0].text
    assert "Draft reply" in channel.sent[0].text


# ── resolving ───────────────────────────────────────────────────────────────
async def test_resolving_returns_to_the_exact_state_it_left(env):
    store, svc, make_tx, _, _ = env
    tx = await make_tx(T.REWORK)
    await svc.raise_for(tx, EscalationReason.AMBIGUOUS_REQUIREMENT, "?")
    await svc.resolve(tx, note="use the cached value")

    saved = await store.get_task_execution(tx.id)
    assert saved.state is T.REWORK                    # not back to the start
    assert saved.human_note == "use the cached value"
    assert saved.resumed_at is not None


async def test_the_humans_note_reaches_the_agent_as_authoritative(env):
    _, svc, make_tx, _, _ = env
    tx = await make_tx()
    await svc.raise_for(tx, EscalationReason.AMBIGUOUS_REQUIREMENT, "?")
    await svc.resolve(tx, note="'fast' means under 200ms")

    suffix = prompt_suffix(tx)
    assert "under 200ms" in suffix
    assert "overrides your earlier interpretation" in suffix


async def test_resuming_without_a_note_adds_nothing_to_the_prompt(env):
    _, svc, make_tx, _, _ = env
    tx = await make_tx()
    await svc.raise_for(tx, EscalationReason.NEEDS_HUMAN_DECISION, "?")
    await svc.resolve(tx)
    assert prompt_suffix(tx) == ""


async def test_after_the_human_merged_we_re_observe_rather_than_redo(env):
    """'I merged it' must not send the agent back to publishing."""
    store, svc, make_tx, _, _ = env
    tx = await make_tx(T.AWAITING_MERGE, published_branch="agent/sprint-31/a")
    await svc.raise_for(tx, EscalationReason.MERGE_AUTHORITY, "yours to merge")
    await svc.resolve(tx, note="merged it")

    assert (await store.get_task_execution(tx.id)).state is T.IN_PR_REVIEW


async def test_resolving_something_not_waiting_on_you_is_a_no_op(env):
    store, svc, make_tx, _, _ = env
    tx = await make_tx(T.IN_PROGRESS)
    await svc.resolve(tx, note="hello?")
    assert (await store.get_task_execution(tx.id)).state is T.IN_PROGRESS


async def test_cancelling_keeps_the_branch(env):
    store, svc, make_tx, _, _ = env
    tx = await make_tx()
    await svc.raise_for(tx, EscalationReason.NEEDS_HUMAN_DECISION, "?")
    await svc.cancel(tx, note="not doing this after all")

    saved = await store.get_task_execution(tx.id)
    assert saved.state is T.CANCELLED
    assert saved.branch == "agent/sprint-31/a"        # nothing is destroyed


# ── the inbox ───────────────────────────────────────────────────────────────
async def test_the_inbox_is_oldest_first_because_that_is_the_order_to_work(env):
    store, svc, make_tx, _, project = env
    first = await make_tx()
    await svc.raise_for(first, EscalationReason.NEEDS_HUMAN_DECISION, "older")

    second = TaskExecution(sprint_execution_id=first.sprint_execution_id,
                           project_id=project.id, provider="file",
                           external_task_id="B", title="Second", state=T.IN_PROGRESS)
    await store.upsert_task_execution(second)
    await svc.raise_for(second, EscalationReason.MERGE_AUTHORITY, "newer")

    items = await svc.inbox()
    assert [i.execution.external_task_id for i in items] == ["A", "B"]
    assert items[0].summary and items[0].detail == "older"


async def test_an_empty_inbox_means_shellmate_is_working(env):
    _, svc, _, _, _ = env
    assert await svc.inbox() == []


async def test_a_task_on_your_merge_button_is_in_the_inbox_too(env):
    """The NEEDS_HUMAN / AWAITING_MERGE distinction matters to the state machine and
    not at all to the person. An inbox that said 'nothing needs you' while three PRs
    waited would be worse than no inbox."""
    store, svc, make_tx, _, _ = env
    tx = await make_tx(T.AWAITING_MERGE, pr_url="https://gh/pull/7")
    await svc.note_needed(tx, EscalationReason.MERGE_AUTHORITY, "green and approved")

    items = await svc.inbox()
    assert [i.id for i in items] == [tx.id]
    assert "button is yours" in items[0].summary
    assert (await store.get_task_execution(tx.id)).state is T.AWAITING_MERGE


async def test_noting_a_need_records_the_intervention_without_stopping_the_task(env):
    store, svc, make_tx, channel, _ = env
    tx = await make_tx(T.AWAITING_MERGE)
    await svc.note_needed(tx, EscalationReason.MERGE_AUTHORITY, "ready")

    events = await store.tail_events(10)
    required = [e for e in events if e.kind == "human.intervention.required"]
    assert required and required[0].data["reason"] == "merge_authority"
    assert required[0].data["blocking"] is False
    assert "ready to merge" in channel.sent[0].text


# ── the CLI surface ─────────────────────────────────────────────────────────
async def _seed_escalation(db_path) -> str:
    store = SqliteStore(str(db_path))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(db_path.parent))
    await store.upsert_project(project)
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1", sprint_name="Sprint 31")
    await store.upsert_sprint_execution(sx)
    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                       provider="file", external_task_id="A",
                       title="Add the tools page", state=T.IN_PR_REVIEW,
                       branch="agent/sprint-31/a",
                       published_branch="agent/sprint-31/a",
                       pr_url="https://github.com/a/b/pull/7")
    await store.upsert_task_execution(tx)
    await EscalationService(store, EventBus(store)).raise_for(
        tx, EscalationReason.NEEDS_HUMAN_TO_HUMAN,
        "bob asked whether this breaks his migration",
        draft="Draft reply (review before sending): it does not.")
    await store.close()
    return tx.id



def test_the_inbox_cli_shows_context_and_resumes(tmp_path):
    # Synchronous on purpose: the CLI owns its own event loop, so the escalation is
    # seeded through a separate `asyncio.run` rather than from an async test body.
    conf = tmp_path / "config.toml"
    conf.write_text(f'data_dir = "{tmp_path}"\n')
    tx_id = asyncio.run(_seed_escalation(tmp_path / "shellmate.db"))

    class _Ref:
        id = tx_id
    tx = _Ref()

    from shellmate.cli.main import app
    listed = runner.invoke(app, ["-c", str(conf), "needs-me", "list"])
    assert listed.exit_code == 0
    assert tx.id in listed.output and "a reply to another person" in listed.output

    shown = runner.invoke(app, ["-c", str(conf), "needs-me", "show", tx.id])
    assert "bob asked whether" in shown.output
    assert "will NOT send this" in shown.output       # unmissable, by design
    assert "pull/7" in shown.output

    resolved = runner.invoke(app, ["-c", str(conf), "needs-me", "resolve", tx.id,
                                   "--note", "I replied; keep going"])
    assert resolved.exit_code == 0 and "resumed as IN_PR_REVIEW" in resolved.output

    empty = runner.invoke(app, ["-c", str(conf), "needs-me", "list"])
    assert "nothing needs you" in empty.output


def test_the_cli_refuses_to_resolve_something_that_is_not_waiting(tmp_path):
    conf = tmp_path / "config.toml"
    conf.write_text(f'data_dir = "{tmp_path}"\n')
    from shellmate.cli.main import app
    missing = runner.invoke(app, ["-c", str(conf), "needs-me", "resolve", "tx_nope"])
    assert "no such task execution" in missing.output


# ── the guard ───────────────────────────────────────────────────────────────
def test_no_code_path_sends_or_merges_on_a_humans_behalf_in_team_mode():
    """The product promise, asserted structurally rather than by example.

    Two things must be true no matter how the code is refactored:
    1. `merge()` is reachable from exactly one decision — `PrAction.MERGE` — and that
       action is unreachable in Team Mode.
    2. No module composes a reply and posts it. Drafts exist; a `post`/`send`/`reply`
       call against a VcsProvider does not.
    """
    # 1. Team Mode can never produce MERGE, whatever else is true.
    green = PrState(exists=True, state="open", mergeable=True, checks_total=3,
                    approvals=5)
    from shellmate.core.models import MergePolicy
    for policy in MergePolicy:
        decision = pr_loop.decide(green, [], mode=OperatingMode.TEAM, policy=policy)
        assert decision.action is not pr_loop.PrAction.MERGE, policy

    # ...and a human comment in Team Mode escalates rather than being answered.
    asked = pr_loop.decide(green, [ReviewComment(id="1", author="bob",
                                                 body="why this approach?")],
                           mode=OperatingMode.TEAM)
    assert asked.action is pr_loop.PrAction.ESCALATE
    assert "will not post this" in asked.draft

    # 2. The VcsProvider port offers no way to post a comment at all — the boundary
    #    is enforced by the absence of the capability, not by remembering not to use
    #    it. If someone adds `post_comment`, this fails and they must think first.
    from shellmate.core.ports import VcsProvider
    verbs = {name for name in dir(VcsProvider) if not name.startswith("_")}
    assert not verbs & {"post_comment", "reply", "comment", "send"}, verbs

    # 3. No service module calls a `.post`/`.reply` on anything.
    services = Path(__file__).resolve().parents[1] / "src" / "shellmate" / "services"
    offenders = [p.name for p in services.glob("*.py")
                 if any(bad in p.read_text()
                        for bad in (".post_comment(", ".reply(", ".send_comment("))]
    assert offenders == [], offenders


def test_the_escalation_service_is_the_only_thing_that_moves_a_task_to_needs_human():
    """Concentrating the boundary in one object is what makes the guard above
    meaningful — otherwise each new caller re-invents (and re-breaks) it."""
    services = Path(__file__).resolve().parents[1] / "src" / "shellmate" / "services"
    allowed = {"escalation.py"}
    offenders = []
    for path in services.glob("*.py"):
        if path.name in allowed:
            continue
        text = path.read_text()
        for line in text.splitlines():
            if "T.NEEDS_HUMAN" in line and "transition_task" in line:
                offenders.append(f"{path.name}: {line.strip()}")
    assert offenders == [], offenders


def test_the_reason_codes_all_have_human_readable_text():
    """A reason code the person cannot read is a reason code that does not help them."""
    from shellmate.services.escalation import HUMAN_READABLE
    missing = [r for r in EscalationReason if r not in HUMAN_READABLE]
    assert missing == []
    # ...and it must actually be prose, not the enum value with the underscores
    # swapped for spaces, which is the usual way this decays.
    for reason, text in HUMAN_READABLE.items():
        assert "_" not in text, reason
        assert text != reason.value.replace("_", " "), reason
        assert len(text.split()) >= 3, reason


# ── pausing a task: reversible, unlike cancel ───────────────────────────────
async def test_pausing_parks_a_task_without_undoing_anything(env):
    """The gap: cancel is terminal and resolve only works at the boundary, so
    "leave this one for now" had no expression — watching one task through the
    pipeline meant destroying the other."""
    store, svc, make_tx, _ch, _p = env
    tx = await make_tx(T.IN_PROGRESS)

    paused = await svc.pause(tx, note="testing RS-1 first")

    assert paused.state is T.BLOCKED
    assert paused.branch == tx.branch          # nothing undone
    assert paused.human_note == "testing RS-1 first"


async def test_a_paused_task_holds_no_sprint_slot(env):
    """The point of pausing. BLOCKED is a wait state, so the other task can run."""
    from shellmate.services.sprint_plan import occupies_slot
    store, svc, make_tx, _ch, _p = env
    tx = await make_tx(T.IN_PROGRESS)
    assert occupies_slot(tx)

    assert not occupies_slot(await svc.pause(tx))


async def test_resolve_un_pauses_without_needing_a_second_verb(env):
    store, svc, make_tx, _ch, _p = env
    tx = await make_tx(T.IN_PROGRESS)
    await svc.pause(tx, note="later")

    resumed = await svc.resolve(await store.get_task_execution(tx.id),
                                note="go ahead")

    assert resumed.state is T.READY
    assert (await store.get_task_execution(tx.id)).state is T.READY


async def test_pausing_a_finished_task_does_nothing(env):
    store, svc, make_tx, _ch, _p = env
    tx = await make_tx(T.DONE)
    assert (await svc.pause(tx)).state is T.DONE


async def test_pausing_twice_is_harmless(env):
    store, svc, make_tx, _ch, _p = env
    tx = await make_tx(T.IN_PROGRESS)
    once = await svc.pause(tx, note="first")
    twice = await svc.pause(once, note="second")
    assert twice.state is T.BLOCKED
    assert twice.human_note == "first", "the second pause overwrote the reason"
