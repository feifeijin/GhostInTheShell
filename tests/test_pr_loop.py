"""Phase E: PR feedback classification, the merge gate, and GitHub payload parsing.

Two properties are load-bearing here and are asserted repeatedly:

* **Escalation beats action.** If any human comment needs a person, ShellMate stops
  even when it could have fixed something else in the same round.
* **Merging is not ours by default.** Only an explicit opt-in, in Solo Mode, with a
  green and non-vacuous signal, produces ``MERGE``.
"""

from __future__ import annotations

from shellmate.adapters.vcs.github import (
    _is_bot,
    _parse_pr_state,
    _parse_rest_reviews,
    _parse_threads,
)
from shellmate.core.models import (
    EscalationReason,
    FindingSource,
    MergePolicy,
    OperatingMode,
)
from shellmate.core.ports import PrState, ReviewComment
from shellmate.services.feedback import FeedbackClass, classify_comment, draft_reply, triage
from shellmate.services.pr_loop import PrAction, decide


def c(body: str, **kw) -> ReviewComment:
    base = dict(id=kw.pop("id", "c1"), author=kw.pop("author", "alice"), body=body)
    base.update(kw)
    return ReviewComment(**base)


def green(**kw) -> PrState:
    base = dict(exists=True, state="open", url="u", mergeable=True, checks_total=2,
                checks_pending=0, approvals=1)
    base.update(kw)
    return PrState(**base)


# ── classification ──────────────────────────────────────────────────────────
def test_concrete_code_requests_are_the_agents_to_fix():
    for body in ("this can be null here", "missing test for the empty case",
                 "please rename `x` to `count`", "add error handling around the fetch"):
        assert classify_comment(c(body)).klass is FeedbackClass.TECHNICAL, body


def test_questions_and_mentions_and_scope_calls_belong_to_a_human():
    for body in ("why did you choose a queue here?",
                 "@bob does this break your migration?",
                 "let's discuss this with the platform team",
                 "please split this PR into two",
                 "this feels out of scope for the ticket"):
        assert classify_comment(c(body)).klass is FeedbackClass.CONVERSATIONAL, body


def test_a_scope_decision_outranks_an_incidental_technical_word():
    """'split this PR' plus 'test' must not be read as 'go add a test'."""
    item = classify_comment(c("please split this PR, the tests are unrelated"))
    assert item.klass is FeedbackClass.CONVERSATIONAL


def test_team_mode_escalates_the_unclassifiable_solo_mode_attempts_it():
    vague = [c("hmm")]
    assert triage(vague, OperatingMode.TEAM).must_escalate is True
    solo = triage(vague, OperatingMode.SOLO)
    assert solo.must_escalate is False and solo.has_work is True


def test_resolved_comments_are_not_relitigated():
    assert triage([c("missing a test", resolved=True)]).has_work is False


def test_escalation_reason_distinguishes_a_question_from_a_decision():
    assert triage([c("@bob thoughts?")], OperatingMode.TEAM).escalation_reason() \
        is EscalationReason.NEEDS_HUMAN_TO_HUMAN
    assert triage([c("this is out of scope")], OperatingMode.TEAM).escalation_reason() \
        is EscalationReason.NEEDS_HUMAN_DECISION


def test_the_draft_reply_is_explicitly_not_sent():
    v = triage([c("why this approach?"), c("missing a null check")], OperatingMode.TEAM)
    text = draft_reply(v.needs_human, v.technical)
    assert "will not post this" in text
    assert "Needs your decision" in text and "why this approach?" in text


# ── the loop: escalation wins ───────────────────────────────────────────────
def test_a_human_question_stops_the_loop_even_with_fixable_work_present():
    d = decide(green(), [c("missing a null check"), c("@carol is this your call?")],
               mode=OperatingMode.TEAM)
    assert d.action is PrAction.ESCALATE
    assert d.escalation is EscalationReason.NEEDS_HUMAN_TO_HUMAN
    # the fixable item is still recorded, so nothing is lost when the human returns
    assert any("null check" in f.message for f in d.findings)


def test_bots_never_trip_the_human_boundary():
    """A linter asking 'why?' is not a colleague asking 'why?'."""
    d = decide(green(), [c("why is this unused import here?", author="github-actions[bot]",
                           is_bot=True)], mode=OperatingMode.TEAM)
    assert d.action is PrAction.REWORK


def test_exhausted_iterations_escalate_rather_than_trying_again():
    d = decide(green(), [c("still missing the test")], iteration=3, max_iterations=3)
    assert d.action is PrAction.ESCALATE
    assert d.escalation is EscalationReason.PR_ITERATIONS_EXHAUSTED


def test_changes_requested_with_no_comment_at_all_is_a_dead_end():
    d = decide(green(changes_requested=True), [])
    assert d.action is PrAction.ESCALATE
    assert d.escalation is EscalationReason.AMBIGUOUS_REQUIREMENT


def test_a_stale_changes_requested_block_waits_for_re_review_not_escalation():
    """GitHub keeps the block until the reviewer returns. That is not ambiguity."""
    d = decide(green(changes_requested=True), [c("missing a test", resolved=True)])
    assert d.action is PrAction.AWAIT_MERGE
    assert "re-review" in d.reason
    assert d.escalation is EscalationReason.MERGE_AUTHORITY


def test_a_closed_pr_is_the_humans_decision_and_is_never_reopened():
    d = decide(PrState(exists=True, state="closed"), [])
    assert d.action is PrAction.ESCALATE
    assert d.escalation is EscalationReason.NEEDS_HUMAN_DECISION


def test_an_already_merged_pr_is_simply_done():
    assert decide(PrState(exists=True, state="merged"), []).action is PrAction.DONE


# ── the loop: rework and waiting ────────────────────────────────────────────
def test_red_ci_becomes_findings_tagged_as_ci():
    d = decide(green(checks_failing=["unit-tests", "lint"]), [])
    assert d.action is PrAction.REWORK
    assert {f.source for f in d.findings} == {FindingSource.CI}
    assert "unit-tests" in " ".join(f.message for f in d.findings)


def test_review_comments_and_red_ci_arrive_in_the_same_rework_round():
    d = decide(green(checks_failing=["unit-tests"]), [c("missing a null check")])
    assert d.action is PrAction.REWORK
    assert {f.source for f in d.findings} == {FindingSource.CI, FindingSource.HUMAN_REVIEW}
    assert "failing check" in d.reason and "review comment" in d.reason


def test_pending_checks_wait_rather_than_merge():
    d = decide(green(checks_pending=1), [], policy=MergePolicy.AUTO_WHEN_GREEN)
    assert d.action is PrAction.WAIT


def test_a_missing_pr_waits_because_publishing_is_eventually_consistent():
    assert decide(PrState(exists=False), []).action is PrAction.WAIT


def test_findings_carry_the_reviewer_and_the_file_location():
    d = decide(green(), [c("missing a null check", author="dana", file="a.ts", line=12)])
    f = d.findings[0]
    assert f.file == "a.ts" and f.line == 12 and f.message.startswith("dana:")


# ── the loop: merge authority ───────────────────────────────────────────────
def test_manual_is_the_default_and_stops_at_await_merge():
    d = decide(green(), [])
    assert d.action is PrAction.AWAIT_MERGE
    assert d.escalation is EscalationReason.MERGE_AUTHORITY


def test_team_mode_refuses_to_merge_even_when_auto_is_configured():
    d = decide(green(), [], mode=OperatingMode.TEAM, policy=MergePolicy.AUTO_WHEN_GREEN)
    assert d.action is PrAction.AWAIT_MERGE
    assert "yours" in d.reason


def test_auto_merge_needs_solo_green_mergeable_and_a_real_signal():
    ok = decide(green(), [], policy=MergePolicy.AUTO_WHEN_GREEN)
    assert ok.action is PrAction.MERGE

    # a conflicting branch is ready in every other respect, and still not ours
    conflicted = decide(green(mergeable=False), [], policy=MergePolicy.AUTO_WHEN_GREEN)
    assert conflicted.action is PrAction.AWAIT_MERGE
    assert "conflicts" in conflicted.reason

    # red CI never even reaches the merge gate — it is rework first
    assert decide(green(checks_failing=["unit"]), [],
                  policy=MergePolicy.AUTO_WHEN_GREEN).action is PrAction.REWORK


def test_auto_merge_refuses_when_nothing_verified_the_change():
    """A repo with no CI is not 'green'; it is silent."""
    silent = green(checks_total=0)
    assert decide(silent, [], policy=MergePolicy.AUTO_WHEN_GREEN).action \
        is PrAction.AWAIT_MERGE
    assert decide(silent, [], policy=MergePolicy.AUTO_WHEN_GREEN,
                  local_gates_passed=True).action is PrAction.MERGE


# ── GitHub payload parsing ──────────────────────────────────────────────────
def test_pr_state_parses_checks_approvals_and_conflicts():
    s = _parse_pr_state({
        "url": "u", "state": "OPEN", "mergeable": "CONFLICTING",
        "reviewDecision": "CHANGES_REQUESTED",
        "latestReviews": [{"state": "APPROVED"}, {"state": "CHANGES_REQUESTED"}],
        "statusCheckRollup": [
            {"name": "unit", "conclusion": "FAILURE"},
            {"name": "lint", "conclusion": "SUCCESS"},
            {"name": "e2e", "status": "IN_PROGRESS"},
            {"context": "legacy-status", "state": "ERROR"}]})
    assert s.exists and s.state == "open" and s.mergeable is False
    assert s.checks_failing == ["unit", "legacy-status"]
    assert s.checks_pending == 1
    assert s.approvals == 1 and s.changes_requested is True
    assert s.ci_red and not s.ci_green


def test_a_thread_collapses_to_one_item_and_keeps_its_resolution():
    comments = _parse_threads({"reviewThreads": {"nodes": [
        {"isResolved": True, "comments": {"nodes": [
            {"id": "1", "path": "a.ts", "line": 4, "body": "old nit",
             "author": {"login": "alice"}}]}},
        {"isResolved": False, "comments": {"nodes": [
            {"id": "2", "path": "b.ts", "line": 9, "body": "null check missing",
             "author": {"login": "bob"}},
            {"id": "3", "body": "agreed", "author": {"login": "alice"}}]}}]}})
    assert len(comments) == 2
    assert comments[0].resolved is True
    unresolved = comments[1]
    assert unresolved.file == "b.ts" and unresolved.line == 9
    assert "null check missing" in unresolved.body
    assert "thread continues" in unresolved.body and "agreed" in unresolved.body


def test_empty_approvals_are_not_treated_as_feedback():
    comments = _parse_threads({"reviews": {"nodes": [
        {"id": "r1", "state": "APPROVED", "body": "", "author": {"login": "a"}},
        {"id": "r2", "state": "COMMENTED", "body": "one thought",
         "author": {"login": "b"}}]}})
    assert [x.id for x in comments] == ["r2"]


def test_the_rest_fallback_reports_everything_unresolved():
    """Without GraphQL there is no resolution data — err toward over-reporting."""
    comments = _parse_rest_reviews({
        "reviews": [{"id": "r1", "state": "COMMENTED", "body": "fix the leak",
                     "author": {"login": "alice"}}],
        "comments": [{"id": "c1", "body": "ping", "author": {"login": "bob"}}]})
    assert len(comments) == 2 and not any(x.resolved for x in comments)


def test_a_whole_pr_conversation_converges():
    """request changes → red CI → fix → approve → stop at the human's button.

    Driving the sequence rather than asserting each state in isolation is what
    catches a loop that oscillates: every round here must move forward.
    """
    review_id = "rev-1"
    actions, iteration = [], 0

    # round 1: the reviewer objects and CI is red
    state = green(checks_failing=["unit"], changes_requested=True)
    comments = [c("missing a null check", file="a.ts", line=4)]
    d = decide(state, comments, iteration=iteration, review_cycle_id=review_id)
    actions.append(d.action)
    assert d.action is PrAction.REWORK
    assert len(d.findings) == 2                       # the comment and the check
    iteration += 1

    # round 2: the fix is pushed; CI is still running
    state = green(checks_pending=2, changes_requested=True)
    comments = [c("missing a null check", file="a.ts", line=4, resolved=True)]
    d = decide(state, comments, iteration=iteration, review_cycle_id=review_id)
    actions.append(d.action)
    assert d.action is PrAction.WAIT

    # round 3: green, comment resolved, reviewer approved
    state = green()
    d = decide(state, comments, iteration=iteration, review_cycle_id=review_id)
    actions.append(d.action)
    assert d.action is PrAction.AWAIT_MERGE
    assert d.escalation is EscalationReason.MERGE_AUTHORITY

    # round 4: the human merged it
    d = decide(PrState(exists=True, state="merged"), comments)
    actions.append(d.action)
    assert actions == [PrAction.REWORK, PrAction.WAIT, PrAction.AWAIT_MERGE,
                       PrAction.DONE]


def test_the_same_state_twice_yields_the_same_decision():
    """`decide` is pure — polling must not produce drift or double-dispatch."""
    state, comments = green(checks_failing=["unit"]), [c("missing a test")]
    first = decide(state, comments, review_cycle_id="r")
    second = decide(state, comments, review_cycle_id="r")
    assert first.action is second.action and first.reason == second.reason
    assert [f.message for f in first.findings] == [f.message for f in second.findings]


def test_bot_authors_are_recognized():
    assert _is_bot("dependabot[bot]") and _is_bot("github-actions") and _is_bot("Codecov")
    assert not _is_bot("alice") and not _is_bot("robot-alice")
