"""Phase F4: advancing a Task from its Runs — subtasks, review, publish, PR, merge.

These tests walk the full lifecycle a Scrum Task goes through, one `advance()` call
per step, because that is exactly how it happens in production: each tick recomputes
from persisted state, so any step that is not idempotent shows up here immediately.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.core.events import utcnow
from shellmate.core.models import (
    AgentRole,
    EscalationReason,
    MergePolicy,
    OperatingMode,
    Project,
    Run,
    RunState,
    SprintExecution,
    Task,
    TaskExecution,
    TaskExecutionState,
)
from shellmate.core.ports import MergeResult, PrState, ReviewComment
from shellmate.core.scrum import SprintRef, SubtaskRef, TaskRef
from shellmate.services.bus import EventBus
from shellmate.services.task_coordinator import TaskCoordinator

T = TaskExecutionState

SPRINT = SprintRef(id="s1", name="Sprint 31")
TASK = TaskRef(id="A", sprint_id="s1", title="Add the tools page",
               description="Add a Tools link", acceptance_criteria="link works")


class FakeVcs:
    def __init__(self):
        self.state = PrState(exists=True, state="open", url="pr/1", mergeable=True,
                             checks_total=1, approvals=1)
        self.comments: list[ReviewComment] = []
        self.merged = False

    name = "fake"

    async def pr_state(self, repo_path, head):
        return self.state

    async def pr_reviews(self, repo_path, head):
        return list(self.comments)

    async def merge(self, repo_path, head, method="squash"):
        self.merged = True
        return MergeResult(merged=True, detail="merged", sha="abc")


@pytest.fixture
async def env(tmp_path):
    store = SqliteStore(str(tmp_path / "c.db"))
    await store.connect()
    await store.migrate()
    project = Project(name="p", path=str(tmp_path), default_agent="mock",
                      gates=["true"])
    await store.upsert_project(project)
    sx = SprintExecution(project_id=project.id, provider="file",
                         external_sprint_id="s1", sprint_name="Sprint 31")
    await store.upsert_sprint_execution(sx)

    worktree = tmp_path / "wt"
    (worktree / ".shellmate").mkdir(parents=True)
    tx = TaskExecution(sprint_execution_id=sx.id, project_id=project.id,
                       provider="file", external_task_id="A", title=TASK.title,
                       branch="agent/sprint-31/a", worktree_path=str(worktree),
                       state=T.IN_PROGRESS)
    await store.upsert_task_execution(tx)

    vcs = FakeVcs()
    coord = TaskCoordinator(store, EventBus(store), vcs)
    yield store, project, sx, tx, coord, vcs, worktree
    await store.close()


async def finished_run(store, project, tx, role=AgentRole.DEVELOPER,
                       state=RunState.COMPLETED, error=None) -> Run:
    """A Run that has already ended — the only kind the coordinator reacts to."""
    order = Task(project_id=project.id, title="work order", prompt="x")
    await store.add_task(order)
    run = Run(task_id=order.id, project_id=project.id, agent="mock", role=role,
              task_execution_id=tx.id, state=state, error=error,
              branch=tx.branch, worktree_path=tx.worktree_path)
    await store.add_run(run)
    return run


def write_verdict(worktree: Path, verdict="approved", findings=None, summary=""):
    (worktree / ".shellmate" / "REVIEW.json").write_text(json.dumps(
        {"verdict": verdict, "summary": summary, "findings": findings or []}))


async def advance(coord, project, sx, tx, subtasks=None):
    return await coord.advance(project, sx, tx, TASK, SPRINT, subtasks or [])


# ── a live Run blocks everything ────────────────────────────────────────────
async def test_a_task_with_a_live_run_is_left_completely_alone(env):
    store, project, sx, tx, coord, _, _ = env
    await finished_run(store, project, tx, state=RunState.RUNNING)
    step = await advance(coord, project, sx, tx)
    assert step.action == "waiting" and "RUNNING" in step.detail
    assert tx.state is T.IN_PROGRESS


# ── subtask sequencing ──────────────────────────────────────────────────────
async def test_subtasks_run_one_at_a_time_in_the_humans_order(env):
    store, project, sx, tx, coord, _, _ = env
    subs = [SubtaskRef(id="A-2", task_id="A", order=2, title="wire it up"),
            SubtaskRef(id="A-1", task_id="A", order=1, title="markup")]

    await finished_run(store, project, tx)
    step = await advance(coord, project, sx, tx, subs)
    assert step.action == "run" and step.role is AgentRole.DEVELOPER
    assert "wire it up" in step.prompt          # A-1 was completed by the run above
    assert tx.completed_subtask_ids == ["A-1"]
    assert tx.state is T.IN_PROGRESS

    await finished_run(store, project, tx)
    step = await advance(coord, project, sx, tx, subs)
    assert step.role is AgentRole.REVIEWER      # both subtasks done -> review
    assert tx.state is T.IN_REVIEW


async def test_a_task_without_subtasks_goes_straight_to_review(env):
    store, project, sx, tx, coord, _, _ = env
    await finished_run(store, project, tx)
    step = await advance(coord, project, sx, tx)
    assert step.role is AgentRole.REVIEWER and tx.state is T.IN_REVIEW


# ── the local review loop ───────────────────────────────────────────────────
async def test_an_approved_review_moves_to_publishing(env):
    store, project, sx, tx, coord, _, worktree = env
    tx.state = T.IN_REVIEW
    await store.upsert_task_execution(tx)
    await finished_run(store, project, tx, role=AgentRole.REVIEWER)
    write_verdict(worktree, summary="looks right")

    step = await advance(coord, project, sx, tx)
    assert step.action == "publish" and tx.state is T.PUBLISHING
    cycles = await store.list_review_cycles(tx.id)
    assert len(cycles) == 1 and cycles[0].summary == "looks right"


async def test_changes_requested_reworks_then_re_reviews(env):
    store, project, sx, tx, coord, _, worktree = env
    tx.state = T.IN_REVIEW
    await store.upsert_task_execution(tx)
    await finished_run(store, project, tx, role=AgentRole.REVIEWER)
    write_verdict(worktree, "changes_requested",
                  [{"severity": "blocking", "file": "a.ts", "message": "leaks"}])

    step = await advance(coord, project, sx, tx)
    assert step.action == "run" and step.role is AgentRole.DEVELOPER
    assert "leaks" in step.prompt and tx.state is T.REWORK
    assert len(await store.list_findings(task_execution_id=tx.id)) == 1

    # the fix run finishes: back to the reviewer, never straight to publish
    await finished_run(store, project, tx)
    step = await advance(coord, project, sx, tx)
    assert step.role is AgentRole.REVIEWER and tx.state is T.IN_REVIEW


async def test_a_missing_verdict_reworks_rather_than_approving(env):
    """Fail closed: a crashed reviewer must never look like an approval."""
    store, project, sx, tx, coord, _, _ = env
    tx.state = T.IN_REVIEW
    await store.upsert_task_execution(tx)
    await finished_run(store, project, tx, role=AgentRole.REVIEWER)

    step = await advance(coord, project, sx, tx)
    assert step.action == "run" and tx.state is T.REWORK


async def test_review_rounds_are_bounded_and_then_escalate(env):
    store, project, sx, tx, coord, _, worktree = env
    tx.state, tx.review_iterations = T.IN_REVIEW, 2
    await store.upsert_task_execution(tx)
    await finished_run(store, project, tx, role=AgentRole.REVIEWER)
    write_verdict(worktree, "changes_requested",
                  [{"severity": "blocking", "message": "still wrong"}])

    step = await advance(coord, project, sx, tx)
    assert step.action == "escalate"
    assert step.escalation is EscalationReason.REVIEW_ITERATIONS_EXHAUSTED
    assert tx.state is T.NEEDS_HUMAN and tx.state_before_escalation is T.IN_REVIEW


async def test_a_failed_run_escalates_with_its_error(env):
    store, project, sx, tx, coord, _, _ = env
    await finished_run(store, project, tx, state=RunState.FAILED,
                       error="auth_error: run `claude login`")
    step = await advance(coord, project, sx, tx)
    assert step.action == "escalate"
    assert step.escalation is EscalationReason.UNRECOVERABLE_ERROR
    assert "claude login" in tx.escalation_detail


# ── the PR loop ─────────────────────────────────────────────────────────────
async def test_a_green_pr_stops_at_the_humans_merge_button_by_default(env):
    store, project, sx, tx, coord, vcs, _ = env
    tx.state, tx.published_branch, tx.pr_url = T.IN_PR_REVIEW, "agent/sprint-31/a", "pr/1"
    await store.upsert_task_execution(tx)

    step = await advance(coord, project, sx, tx)
    assert tx.state is T.AWAITING_MERGE
    assert step.escalation is EscalationReason.MERGE_AUTHORITY
    assert vcs.merged is False


async def test_pr_comments_become_findings_and_a_fix_run(env):
    store, project, sx, tx, coord, vcs, _ = env
    tx.state, tx.published_branch = T.IN_PR_REVIEW, "agent/sprint-31/a"
    await store.upsert_task_execution(tx)
    vcs.comments = [ReviewComment(id="c1", author="dana", body="missing a null check",
                                  file="a.ts", line=4)]

    step = await advance(coord, project, sx, tx)
    assert step.action == "run" and step.role is AgentRole.DEVELOPER
    assert "null check" in step.prompt
    assert tx.state is T.PR_REWORK and tx.pr_review_iterations == 1

    # the fix lands: re-publish to the same branch, same PR. The state stays
    # PR_REWORK until the push actually happens — claiming "in review" before the
    # code is on the remote would be a lie the next tick would have to undo.
    await finished_run(store, project, tx)
    step = await advance(coord, project, sx, tx)
    assert step.action == "publish"
    assert step.next_state is T.IN_PR_REVIEW and tx.state is T.PR_REWORK


async def test_a_teammate_question_escalates_with_a_draft_reply(env):
    store, project, sx, tx, coord, vcs, _ = env
    sx.mode = OperatingMode.TEAM
    tx.state, tx.published_branch = T.IN_PR_REVIEW, "agent/sprint-31/a"
    await store.upsert_task_execution(tx)
    vcs.comments = [ReviewComment(id="c1", author="bob",
                                  body="@carol does this break your migration?")]

    step = await advance(coord, project, sx, tx)
    assert step.action == "escalate"
    assert step.escalation is EscalationReason.NEEDS_HUMAN_TO_HUMAN
    events = await store.tail_events(20)
    escalation = next(e for e in events
                      if e.kind == "human.intervention.required")
    assert "will not post this" in escalation.data["draft"]


async def test_auto_merge_only_happens_when_the_project_opted_in(env):
    store, project, sx, tx, coord, vcs, _ = env
    project.merge_policy = MergePolicy.AUTO_WHEN_GREEN
    tx.state, tx.published_branch = T.IN_PR_REVIEW, "agent/sprint-31/a"
    await store.upsert_task_execution(tx)

    step = await advance(coord, project, sx, tx)
    assert step.action == "done" and vcs.merged is True
    assert tx.state is T.DONE


async def test_an_already_merged_pr_finishes_the_task(env):
    store, project, sx, tx, coord, vcs, _ = env
    tx.state, tx.published_branch = T.IN_PR_REVIEW, "agent/sprint-31/a"
    await store.upsert_task_execution(tx)
    vcs.state = PrState(exists=True, state="merged", url="pr/1")

    step = await advance(coord, project, sx, tx)
    assert step.action == "done" and tx.state is T.DONE


async def test_a_task_waiting_on_a_human_is_never_touched(env):
    store, project, sx, tx, coord, _, _ = env
    for parked in (T.NEEDS_HUMAN, T.AWAITING_MERGE, T.DONE, T.CANCELLED):
        tx.state = parked
        step = await advance(coord, project, sx, tx)
        assert step.action == "waiting"
        assert tx.state is parked


# ── resolving an escalation must actually resolve it ────────────────────────
async def test_a_resolved_failure_is_not_escalated_again(env):
    """The escalate/resolve loop.

    A failed Run does not stop being the newest Run — nothing replaces it until a
    new one starts. So the coordinator re-read the same row every tick and raised
    the identical escalation seconds after the human cleared it. Resolving produced
    another prompt, and the Task could never leave the boundary.

    Seen live: RS-2 came back with a byte-identical `vue-tsc: command not found`
    two minutes after being resolved, with no agent run in between.
    """
    store, project, sx, tx, coord, _vcs, _wt = env
    tx.state = T.IN_PROGRESS
    await store.upsert_task_execution(tx)
    await finished_run(store, project, tx, state=RunState.FAILED, error="the gate could not run: npm run type-check")

    first = await coord.advance(project, sx, tx, TASK, SPRINT)
    assert first.action == "escalate"
    assert (await store.get_task_execution(tx.id)).state is T.NEEDS_HUMAN

    resumed = await coord.escalations.resolve(
        await store.get_task_execution(tx.id), note="node_modules is linked now")

    second = await coord.advance(project, sx, resumed, TASK, SPRINT)
    assert second.action == "run", "bounced straight back to the boundary"
    assert second.role is AgentRole.DEVELOPER


async def test_the_humans_note_reaches_the_retry(env):
    """Resuming without it walks into the same wall again."""
    store, project, sx, tx, coord, _vcs, _wt = env
    tx.state = T.IN_PROGRESS
    await store.upsert_task_execution(tx)
    await finished_run(store, project, tx, state=RunState.FAILED, error="gate failed")
    await coord.advance(project, sx, tx, TASK, SPRINT)
    resumed = await coord.escalations.resolve(
        await store.get_task_execution(tx.id), note="the toolchain is installed now")

    step = await coord.advance(project, sx, resumed, TASK, SPRINT)
    assert "the toolchain is installed now" in step.prompt
    assert "authoritative" in step.prompt.lower()


async def test_a_failure_the_human_has_not_seen_still_escalates(env):
    """The guard is "already handled", not "ever resumed". A Task resumed an hour
    ago that fails again now is a new failure and must still reach a human."""
    store, project, sx, tx, coord, _vcs, _wt = env
    tx.state = T.IN_PROGRESS
    tx.resumed_at = utcnow() - timedelta(hours=1)
    await store.upsert_task_execution(tx)
    await finished_run(store, project, tx, state=RunState.FAILED, error="a brand new failure")

    step = await coord.advance(project, sx, tx, TASK, SPRINT)
    assert step.action == "escalate"
