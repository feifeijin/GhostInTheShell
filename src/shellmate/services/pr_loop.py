"""The PR loop: given the state of a pull request, decide what happens next.

This module is deliberately a **pure function over observed state** (PLAN-v0.2 §6.4).
It performs no I/O, so the whole policy — including every rule about when ShellMate
is allowed to merge — can be read in one file and tested exhaustively. The Task
coordinator observes (PrState + comments), calls :func:`decide`, and acts.

Precedence is the design, not an implementation detail. From highest to lowest:

1. **Terminal remote states** — merged or closed by a human. Their decision wins.
2. **Anything a human must handle** — escalate before doing work, because a question
   in the thread may invalidate the fix we were about to make.
3. **Exhausted iterations** — a loop that has not converged is a loop that needs a
   person, not another attempt.
4. **Real defects** — red CI and technical review comments become rework.
5. **Incomplete signal** — checks still running; wait rather than guess.
6. **Merge authority** — and by default, that authority is not ours.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from shellmate.core.models import (
    EscalationReason,
    Finding,
    MergePolicy,
    OperatingMode,
)
from shellmate.core.ports import PrState, ReviewComment
from shellmate.services.feedback import (
    ClassifiedFeedback,
    draft_reply,
    findings_from,
    findings_from_ci,
    triage,
)


class PrAction(str, Enum):
    WAIT = "wait"                 # signal incomplete; observe again later
    REWORK = "rework"             # dispatch a developer run against the findings
    ESCALATE = "escalate"         # stop; a human owns this
    MERGE = "merge"               # policy permits us to press the button
    AWAIT_MERGE = "await_merge"   # ready, but the button is the human's
    DONE = "done"                 # already merged upstream


@dataclass
class PrDecision:
    action: PrAction
    reason: str = ""
    findings: list[Finding] = field(default_factory=list)
    escalation: EscalationReason | None = None
    draft: str = ""
    handled: list[ClassifiedFeedback] = field(default_factory=list)

    @property
    def is_terminal(self) -> bool:
        return self.action in (PrAction.DONE, PrAction.ESCALATE)


def decide(state: PrState, comments: list[ReviewComment], *,
           mode: OperatingMode = OperatingMode.SOLO,
           policy: MergePolicy = MergePolicy.MANUAL,
           iteration: int = 0, max_iterations: int = 3,
           review_cycle_id: str = "",
           local_gates_passed: bool = False) -> PrDecision:
    # 1. The remote is the authority on whether this is over.
    if state.state == "merged":
        return PrDecision(PrAction.DONE, "pull request already merged")
    if state.state == "closed":
        return PrDecision(PrAction.ESCALATE, "pull request was closed without merging",
                          escalation=EscalationReason.NEEDS_HUMAN_DECISION)
    if not state.exists:
        # Publishing can be eventually consistent; waiting is cheap, guessing is not.
        return PrDecision(PrAction.WAIT, state.detail or "no pull request visible yet")

    # 2. Bots are noisy but they are not people. Their comments become findings like
    #    any other tool output; only humans can trip the Human Boundary.
    human_comments = [c for c in comments if not c.is_bot]
    bot_comments = [c for c in comments if c.is_bot]

    verdict = triage(human_comments, mode)
    bot_verdict = triage(bot_comments, mode)
    actionable = verdict.technical + [
        i for i in bot_verdict.technical + bot_verdict.needs_human]

    if verdict.must_escalate:
        return PrDecision(
            PrAction.ESCALATE,
            f"{len(verdict.needs_human)} review comment(s) need you",
            findings=findings_from(actionable, review_cycle_id),
            escalation=verdict.escalation_reason(),
            draft=draft_reply(verdict.needs_human, verdict.technical),
            handled=verdict.needs_human)

    # 3. A loop that will not converge is a loop that needs a person.
    if iteration >= max_iterations and (actionable or state.ci_red
                                        or state.changes_requested):
        return PrDecision(
            PrAction.ESCALATE,
            f"{iteration} PR rework iterations without convergence",
            findings=findings_from(actionable, review_cycle_id),
            escalation=EscalationReason.PR_ITERATIONS_EXHAUSTED,
            draft=draft_reply([], verdict.technical))

    # 4. Real, mechanical defects — fix them.
    findings = findings_from(actionable, review_cycle_id)
    findings += findings_from_ci(state.checks_failing, review_cycle_id)
    if findings:
        why = []
        if state.checks_failing:
            why.append(f"{len(state.checks_failing)} failing check(s)")
        if actionable:
            why.append(f"{len(actionable)} review comment(s)")
        return PrDecision(PrAction.REWORK, " and ".join(why), findings=findings,
                          handled=actionable)

    # 5. Don't act on an incomplete signal.
    if state.checks_pending:
        return PrDecision(PrAction.WAIT,
                          f"{state.checks_pending} check(s) still running")

    # 6. A standing "changes requested" with nothing left to act on. Two very
    #    different situations share this shape, and conflating them is what makes
    #    an agent feel broken:
    #
    #    - we just resolved every comment and pushed — the block is stale and only
    #      the reviewer can lift it, so wait for them rather than crying ambiguity;
    #    - the PR was blocked without a single comment — we genuinely cannot tell
    #      what was wanted, and guessing would waste a quota window.
    if state.changes_requested:
        if comments:
            return PrDecision(
                PrAction.AWAIT_MERGE,
                "feedback addressed; waiting for the reviewer to re-review",
                escalation=EscalationReason.MERGE_AUTHORITY)
        return PrDecision(
            PrAction.ESCALATE,
            "changes requested with no comment explaining what to change",
            escalation=EscalationReason.AMBIGUOUS_REQUIREMENT)

    # 7. Merge authority.
    return _merge_decision(state, mode, policy, local_gates_passed)


def _merge_decision(state: PrState, mode: OperatingMode, policy: MergePolicy,
                    local_gates_passed: bool) -> PrDecision:
    if mode is OperatingMode.TEAM:
        # Non-negotiable. In a shared repository, merging is a social act.
        return PrDecision(PrAction.AWAIT_MERGE, "team mode: merging is always yours",
                          escalation=EscalationReason.MERGE_AUTHORITY)
    if policy is not MergePolicy.AUTO_WHEN_GREEN:
        return PrDecision(PrAction.AWAIT_MERGE, "merge_policy is manual",
                          escalation=EscalationReason.MERGE_AUTHORITY)
    if state.mergeable is False:
        return PrDecision(PrAction.AWAIT_MERGE, "branch conflicts with the base",
                          escalation=EscalationReason.MERGE_AUTHORITY)
    if not state.ci_green:
        return PrDecision(PrAction.AWAIT_MERGE, "CI is not green",
                          escalation=EscalationReason.MERGE_AUTHORITY)
    if not state.checks_total and not local_gates_passed:
        # "Green" with nothing to be green about. Auto-merging here would mean no
        # machine anywhere verified this change — the opposite of what the operator
        # opted into when they enabled auto_when_green.
        return PrDecision(
            PrAction.AWAIT_MERGE,
            "nothing verified this change: no CI checks and no local gates",
            escalation=EscalationReason.MERGE_AUTHORITY)
    return PrDecision(PrAction.MERGE, "solo mode, green, and no unresolved feedback")
