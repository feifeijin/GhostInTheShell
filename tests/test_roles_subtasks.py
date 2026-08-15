"""Phase C: agent roles and ordered subtask sequencing."""

from __future__ import annotations

from shellmate.core.models import AgentRole, SprintExecution, TaskExecution
from shellmate.core.scrum import SubtaskRef, TaskProviderState, TaskRef
from shellmate.services import subtasks as sq
from shellmate.services.roles import (
    DEVELOPER,
    REVIEW_FILE,
    REVIEWER,
    developer_instructions,
    policy_for,
    reviewer_instructions,
)

TASK = TaskRef(id="T-1", sprint_id="s1", title="Add caching",
               description="Cache scraper results",
               acceptance_criteria="6h TTL; unit tests present")


def flat(text: str) -> str:
    """Collapse whitespace so prose assertions survive line wrapping."""
    return " ".join(text.split())


def tx(**kw) -> TaskExecution:
    base = dict(sprint_execution_id="sx", project_id="p", provider="file",
                external_task_id="T-1")
    base.update(kw)
    return TaskExecution(**base)


# ── roles ───────────────────────────────────────────────────────────────────
def test_roles_differ_in_prompt_and_write_intent_not_in_adapter():
    assert policy_for(AgentRole.DEVELOPER) is DEVELOPER
    assert policy_for(AgentRole.REVIEWER) is REVIEWER
    assert DEVELOPER.writes_code is True and REVIEWER.writes_code is False
    assert DEVELOPER.system_append != REVIEWER.system_append


def test_developer_is_told_not_to_run_ahead_or_push():
    s = flat(DEVELOPER.system_append)
    assert "Do not start later subtasks" in s
    # Widened after the first real sprint: the agent tried `git add`/`commit`/
    # `restore` and was denied each time, at full price. Publishing was never the
    # only git verb worth forbidding.
    assert "Do not run git write commands" in s
    assert "push" in s
    assert "REVIEW.json" in s          # and not to touch the reviewer's file


def test_reviewer_contract_is_explicit_about_blocking_vs_advisory():
    s = flat(REVIEWER.system_append)
    assert REVIEW_FILE in s
    assert '"blocking"' in s and '"advisory"' in s
    assert "must never block" in s     # style nits cannot stall the loop
    assert "did not write this code" in s


def test_reviewer_is_told_to_approve_work_it_would_have_written_differently():
    """Guards against the reviewer rewriting rather than judging."""
    assert "even if you would have written it differently" in flat(REVIEWER.system_append)


# ── developer prompt ────────────────────────────────────────────────────────
def test_developer_prompt_carries_goal_and_acceptance_criteria():
    p = flat(developer_instructions(TASK, None))
    assert "T-1" in p and "Add caching" in p
    assert "6h TTL" in p
    assert "no subtasks" in p


def test_developer_prompt_scopes_to_one_subtask():
    sub = SubtaskRef(id="T-1.2", task_id="T-1", order=2, title="Wire up the cache",
                     description="Use the client from 1")
    p = flat(developer_instructions(TASK, sub))
    assert "Wire up the cache" in p and "(2)" in p
    assert "later subtasks belong to other runs" in p or "Use the client from 1" in p


def test_developer_prompt_includes_the_ledger_when_resuming():
    p = flat(developer_instructions(TASK, None, ledger_text="## Next steps\n- finish it"))
    assert "do not redo completed work" in p
    assert "finish it" in p


# ── reviewer prompt ─────────────────────────────────────────────────────────
def test_reviewer_prompt_excludes_developer_context():
    """A reviewer that reads the developer's reasoning tends to agree with it."""
    p = flat(reviewer_instructions(TASK, "3 files changed"))
    assert "6h TTL" in p                      # criteria: yes
    assert "3 files changed" in p             # the diff: yes
    assert "LEDGER" not in p.upper()          # the developer's reasoning: no


def test_reviewer_prompt_lists_previous_findings_on_a_second_pass():
    p = flat(reviewer_instructions(TASK, "diff", previous_findings=["cache bypassed on retry"]))
    assert "cache bypassed on retry" in p
    assert "Verify each one was addressed" in p
    assert "pre-existing issues" in p         # don't scope-creep the review


# ── subtask sequencing ──────────────────────────────────────────────────────
def test_task_without_subtasks_runs_once_then_is_finished():
    """ADR-0008: one implicit subtask, so no caller needs a special case."""
    t = tx()
    first = sq.next_subtask(t, [])
    assert first is not None and sq.is_implicit(first)
    assert sq.for_prompt(first) is None       # never shown to the agent as a subtask

    sq.mark_complete(t, first)
    assert sq.next_subtask(t, []) is None
    assert sq.remaining_count(t, []) == 0


def test_subtasks_execute_in_human_order_regardless_of_provider_order():
    subs = [SubtaskRef(id="b", task_id="T-1", order=2, title="second"),
            SubtaskRef(id="a", task_id="T-1", order=1, title="first"),
            SubtaskRef(id="c", task_id="T-1", order=3, title="third")]
    t = tx()
    seen = []
    for _ in range(3):
        nxt = sq.next_subtask(t, subs)
        seen.append(nxt.title)
        sq.mark_complete(t, nxt)
    assert seen == ["first", "second", "third"]
    assert sq.next_subtask(t, subs) is None


def test_completion_is_idempotent():
    subs = [SubtaskRef(id="a", task_id="T-1", order=1, title="first")]
    t = tx()
    sub = sq.next_subtask(t, subs)
    sq.mark_complete(t, sub)
    sq.mark_complete(t, sub)
    assert t.completed_subtask_ids == ["a"]


def test_subtask_marked_done_in_the_tracker_is_skipped_not_redone():
    """The tracker is the system of record — if a human ticked it off, respect that."""
    subs = [SubtaskRef(id="a", task_id="T-1", order=1, title="first",
                       state=TaskProviderState.DONE),
            SubtaskRef(id="b", task_id="T-1", order=2, title="second")]
    t = tx()
    assert sq.next_subtask(t, subs).id == "b"
    assert sq.remaining_count(t, subs) == 1


def test_remaining_count_tracks_progress():
    subs = [SubtaskRef(id=x, task_id="T-1", order=i + 1, title=x)
            for i, x in enumerate("abc")]
    t = tx()
    assert sq.remaining_count(t, subs) == 3
    sq.mark_complete(t, subs[0])
    assert sq.remaining_count(t, subs) == 2


def test_current_order_is_recorded_for_progress_reporting():
    subs = [SubtaskRef(id="a", task_id="T-1", order=1, title="first"),
            SubtaskRef(id="b", task_id="T-1", order=2, title="second")]
    t = tx()
    sq.mark_complete(t, sq.next_subtask(t, subs))
    assert t.current_subtask_order == 1
    sq.mark_complete(t, sq.next_subtask(t, subs))
    assert t.current_subtask_order == 2


def test_sprint_execution_defaults_are_conservative():
    """Parallelism multiplies quota burn, so the default is deliberately low."""
    sx = SprintExecution(project_id="p", provider="file", external_sprint_id="s")
    assert sx.max_concurrent_tasks == 2
