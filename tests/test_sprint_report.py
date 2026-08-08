"""Phase H: Demo Brief and Retro Draft, derived from the event log.

The load-bearing test here is
`test_intervention_metrics_come_from_events_alone` — it passes **no execution rows**,
only a synthetic event log, and still gets the §1.5 numbers out. If someone stops
emitting the two human.intervention.* events, the intervention rate silently becomes
a lie, and that test is the thing that notices.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import (
    EscalationReason,
    Project,
    SprintExecution,
    TaskExecution,
    TaskExecutionState,
    Usage,
)
from shellmate.services.sprint_report import (
    build,
    compute_metrics,
    demo_brief,
    retro_draft,
    write,
)

T = TaskExecutionState

SX = SprintExecution(project_id="p", provider="file", external_sprint_id="s1",
                     sprint_name="Sprint 31", sprint_goal="Ship the tools page")


def tx(external_id, *, state=T.DONE, priority=100, title="", **kw) -> TaskExecution:
    return TaskExecution(sprint_execution_id=SX.id, project_id="p", provider="file",
                         external_task_id=external_id, state=state, priority=priority,
                         title=title or f"Task {external_id}", **kw)


def _all_exist(paths) -> bool:
    return all(Path(p).exists() for p in paths)


def _exists(path) -> bool:
    return Path(path).exists()


def ev(kind, **data) -> PlatformEvent:
    return PlatformEvent(kind=kind, project_id="p", data=data)


# ── metrics ─────────────────────────────────────────────────────────────────
def test_intervention_metrics_come_from_events_alone():
    """The §1.5 guarantee. No execution rows are passed — only history."""
    events = [
        ev(EventKind.TASK_DISCOVERED, task_execution_id="tx1"),
        ev(EventKind.TASK_DISCOVERED, task_execution_id="tx2"),
        ev(EventKind.TASK_DISCOVERED, task_execution_id="tx3"),
        ev(EventKind.HUMAN_INTERVENTION_REQUIRED, task_execution_id="tx1",
           reason=EscalationReason.AMBIGUOUS_REQUIREMENT.value),
        ev(EventKind.HUMAN_INTERVENTION_RESOLVED, task_execution_id="tx1"),
        ev(EventKind.HUMAN_INTERVENTION_REQUIRED, task_execution_id="tx1",
           reason=EscalationReason.MERGE_AUTHORITY.value),
    ]
    m = compute_metrics(events)
    assert m.tasks_total == 3
    assert m.interventions == 2                  # two stops...
    assert m.tasks_escalated == 1                # ...on one task
    assert m.tasks_zero_intervention == 2
    assert m.zero_intervention_share == pytest.approx(2 / 3)
    assert m.intervention_reasons["ambiguous_requirement"] == 1


def test_the_clean_share_is_measured_against_all_tasks_not_completions():
    """Otherwise a sprint that escalated everything and finished one thing would
    report a flattering number."""
    events = [ev(EventKind.TASK_DISCOVERED, task_execution_id=f"tx{i}") for i in range(4)]
    events += [ev(EventKind.HUMAN_INTERVENTION_REQUIRED, task_execution_id="tx0",
                  reason="needs_human_decision")]
    executions = [tx("A", state=T.DONE), tx("B", state=T.NEEDS_HUMAN),
                  tx("C", state=T.NEEDS_HUMAN), tx("D", state=T.NEEDS_HUMAN)]
    m = compute_metrics(events, executions)
    assert m.tasks_done == 1 and m.tasks_total == 4
    assert m.zero_intervention_share <= 1.0


def test_review_iterations_and_first_pass_approval():
    events = [
        ev(EventKind.REVIEW_COMPLETED, iteration=1, verdict="approved"),
        ev(EventKind.REVIEW_COMPLETED, iteration=1, verdict="changes_requested"),
        ev(EventKind.REVIEW_COMPLETED, iteration=2, verdict="approved"),
    ]
    m = compute_metrics(events)
    assert m.review_iterations[1] == 2 and m.review_iterations[2] == 1
    assert m.approvals_by_iteration[1] == 1
    assert m.first_pass_approval_share == pytest.approx(0.5)


def test_quota_and_failure_counts():
    events = [ev(EventKind.QUOTA_OBSERVED, provider="anthropic"),
              ev(EventKind.QUOTA_OBSERVED, provider="anthropic"),
              ev(EventKind.RUN_STATE, to="FAILED"),
              ev(EventKind.RUN_STATE, to="COMPLETED")]
    m = compute_metrics(events)
    assert m.quota_interruptions == 2 and m.runs_failed == 1


def test_an_empty_sprint_produces_zeroes_not_a_crash():
    m = compute_metrics([])
    assert m.tasks_total == 0 and m.zero_intervention_share == 0.0
    assert m.first_pass_approval_share == 0.0


# ── the demo brief ──────────────────────────────────────────────────────────
def test_the_demo_sequence_follows_the_humans_priority():
    executions = [tx("C", priority=90, title="Nice to have"),
                  tx("A", priority=1, title="The important one"),
                  tx("B", priority=50, title="The middle one")]
    text = demo_brief(SX, executions, compute_metrics([], executions))
    assert text.index("The important one") < text.index("The middle one")
    assert text.index("The middle one") < text.index("Nice to have")


def test_the_demo_brief_links_to_the_tracker_and_the_pr():
    executions = [tx("A", external_url="https://ado/A", pr_url="https://gh/pull/7",
                     branch="agent/sprint-31/a")]
    text = demo_brief(SX, executions, compute_metrics([], executions))
    assert "https://ado/A" in text and "https://gh/pull/7" in text
    assert "agent/sprint-31/a" in text
    assert "Ship the tools page" in text          # the goal, front and centre


def test_incomplete_tasks_say_why_in_plain_language():
    executions = [
        tx("A", state=T.NEEDS_HUMAN,
           escalation_reason=EscalationReason.AMBIGUOUS_REQUIREMENT,
           escalation_detail="what does 'fast' mean?"),
        tx("B", state=T.AWAITING_MERGE),
        tx("C", state=T.IN_PROGRESS)]
    text = demo_brief(SX, executions, compute_metrics([], executions))
    assert "the requirement is ambiguous" in text
    assert "that button is yours" in text
    assert "still in progress" in text
    assert "what does 'fast' mean?" in text       # surfaced as a known limitation


def test_a_sprint_that_shipped_nothing_says_so_without_pretending():
    executions = [tx("A", state=T.NEEDS_HUMAN)]
    text = demo_brief(SX, executions, compute_metrics([], executions))
    assert "Nothing completed this sprint" in text


def test_cost_is_reported_honestly_for_subscription_users():
    executions = [tx("A", usage=Usage(tokens_in=1000, tokens_out=500, cost_usd=0.42))]
    text = demo_brief(SX, executions, compute_metrics([], executions))
    assert "1,500" in text
    assert "quota, not billing" in text


# ── the retro draft ─────────────────────────────────────────────────────────
def test_the_retro_is_marked_as_material_not_conclusions():
    text = retro_draft(SX, [], compute_metrics([]))
    assert "not conclusions" in text
    assert "ShellMate was not in the room" in text


def test_the_retro_breaks_interventions_down_by_readable_reason():
    events = [ev(EventKind.TASK_DISCOVERED, task_execution_id="tx1"),
              ev(EventKind.HUMAN_INTERVENTION_REQUIRED, task_execution_id="tx1",
                 reason=EscalationReason.AMBIGUOUS_REQUIREMENT.value),
              ev(EventKind.HUMAN_INTERVENTION_REQUIRED, task_execution_id="tx1",
                 reason=EscalationReason.AMBIGUOUS_REQUIREMENT.value)]
    text = retro_draft(SX, [], compute_metrics(events))
    assert "the requirement is ambiguous | 2" in text
    assert "acceptance criteria" in text.lower()   # the suggestion for that reason


def test_suggestions_are_offered_as_suggestions():
    events = [ev(EventKind.QUOTA_OBSERVED) for _ in range(5)]
    events += [ev(EventKind.TASK_DISCOVERED, task_execution_id=f"tx{i}") for i in range(2)]
    events += [ev(EventKind.HUMAN_INTERVENTION_REQUIRED, task_execution_id="tx0",
                  reason="needs_human_decision"),
               ev(EventKind.HUMAN_INTERVENTION_REQUIRED, task_execution_id="tx1",
                  reason="needs_human_decision")]
    text = retro_draft(SX, [], compute_metrics(events))
    assert "for you to judge" in text
    assert "quota interruptions" in text
    assert "the fix is usually in planning" in text


def test_a_perfect_sprint_says_nothing_stands_out():
    text = retro_draft(SX, [tx("A")], compute_metrics([], [tx("A")]))
    assert "No interventions were needed" in text
    assert "Nothing is waiting on a human" in text


# ── writing ─────────────────────────────────────────────────────────────────
@pytest.fixture
async def store(tmp_path):
    s = SqliteStore(str(tmp_path / "h.db"))
    await s.connect()
    await s.migrate()
    project = Project(name="p", path=str(tmp_path))
    await s.upsert_project(project)
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1", sprint_name="Sprint 31",
                         sprint_goal="Ship it")
    await s.upsert_sprint_execution(sx)
    await s.upsert_task_execution(
        TaskExecution(sprint_execution_id=sx.id, project_id=project.id, provider="file",
                      external_task_id="A", title="Tools page", state=T.DONE))
    yield s, sx, tmp_path
    await s.close()


async def test_artifacts_are_built_from_the_real_store(store):
    s, sx, _ = store
    demo, retro = await build(s, sx)
    assert "Sprint 31" in demo and "Tools page" in demo
    assert "Retrospective Draft" in retro


async def test_artifacts_are_written_outside_the_users_repository(store):
    """Zero footprint: a sprint report is ShellMate's output about its own work."""
    s, sx, tmp_path = store
    paths = await write(s, sx, str(tmp_path / "data"))
    assert len(paths) == 2
    assert all("sprints/sprint-31" in p for p in paths)
    assert _all_exist(paths)
    # the project directory itself is untouched
    assert not _exists(tmp_path / "docs")


async def test_writing_twice_overwrites_rather_than_accumulating(store):
    s, sx, tmp_path = store
    first = await write(s, sx, str(tmp_path / "data"))
    second = await write(s, sx, str(tmp_path / "data"))
    assert first == second
