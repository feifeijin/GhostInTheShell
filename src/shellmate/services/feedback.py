"""PR feedback: what the agent may fix, and what belongs to a human (PLAN-v0.2 §6.5).

This is where the Human Boundary is actually decided. Every unresolved review comment
is classified into one of three buckets:

- **technical** — unambiguous, actionable, about the code → the agent fixes it
- **conversational** — asks a question, requests a decision, or invokes another
  person/team → escalate; the agent may *draft* a reply but never send it
- **ambiguous** — we are not confident → escalate

The bias is deliberate: in Team Mode an unnecessary escalation costs the human ten
seconds, while an agent that answers a colleague on their behalf costs trust that is
very hard to win back. When in doubt, stop.

Classification is keyword-based on purpose. An LLM classifier would be more nuanced
and far less predictable, and predictability is the property that matters at a trust
boundary — a human can read these rules and know what the system will do.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum

from shellmate.core.models import (
    EscalationReason,
    Finding,
    FindingSeverity,
    FindingSource,
    OperatingMode,
)
from shellmate.core.ports import ReviewComment

log = logging.getLogger(__name__)


class FeedbackClass(str, Enum):
    TECHNICAL = "technical"
    CONVERSATIONAL = "conversational"
    AMBIGUOUS = "ambiguous"


# Someone is being asked something, or a decision is being sought.
_QUESTION = re.compile(
    r"\b(why|what do you think|thoughts\?|could you explain|can you clarify|"
    r"is there a reason|wdyt|any reason|shall we|should we|do we (?:want|need))\b",
    re.I)

# The comment pulls in another person, team, or a process decision.
_HUMAN_LOOP = re.compile(
    r"(@[A-Za-z0-9_\-]+|\bteam\b|\bwith (?:the )?(?:security|design|platform|infra|"
    r"backend|frontend|product)\b|\bask\b|\bcheck with\b|\balign\b|\bdiscuss\b|"
    r"\bsync\b|\bmeeting\b|\bproduct owner\b|\bstakeholder\b)", re.I)

# Scope or process changes a human owns.
_DECISION = re.compile(
    r"\b(split this (?:pr|mr)|out of scope|different approach|rearchitect|redesign|"
    r"revert this|do we still need|deprecate|hold off|postpone|another ticket|"
    r"separate (?:pr|ticket|issue))\b", re.I)

# Concrete, mechanical requests about the code.
_TECHNICAL = re.compile(
    r"\b(null|nil|undefined|leak|race|deadlock|typo|rename|extract|missing|"
    r"unused|import|test|tests|assert|error handling|exception|edge case|"
    r"off.by.one|boundary|validate|sanitiz|escape|log|logging|timeout|retry|"
    r"index|type|typing|lint|format|docstring|comment)\b", re.I)


@dataclass
class ClassifiedFeedback:
    comment: ReviewComment
    klass: FeedbackClass
    reason: str = ""

    @property
    def actionable_by_agent(self) -> bool:
        return self.klass is FeedbackClass.TECHNICAL


@dataclass
class FeedbackTriage:
    """The verdict over a whole round of PR feedback."""

    technical: list[ClassifiedFeedback] = field(default_factory=list)
    needs_human: list[ClassifiedFeedback] = field(default_factory=list)
    mode: OperatingMode = OperatingMode.SOLO

    @property
    def has_work(self) -> bool:
        return bool(self.technical)

    @property
    def must_escalate(self) -> bool:
        return bool(self.needs_human)

    def escalation_reason(self) -> EscalationReason:
        for item in self.needs_human:
            if item.klass is FeedbackClass.AMBIGUOUS:
                continue
            if _HUMAN_LOOP.search(item.comment.body) or _QUESTION.search(item.comment.body):
                return EscalationReason.NEEDS_HUMAN_TO_HUMAN
            return EscalationReason.NEEDS_HUMAN_DECISION
        return EscalationReason.AMBIGUOUS_REQUIREMENT


def classify_comment(comment: ReviewComment,
                     mode: OperatingMode = OperatingMode.SOLO) -> ClassifiedFeedback:
    body = comment.body or ""

    if _DECISION.search(body):
        return ClassifiedFeedback(comment, FeedbackClass.CONVERSATIONAL,
                                  "asks for a scope or process decision")
    if _HUMAN_LOOP.search(body):
        return ClassifiedFeedback(comment, FeedbackClass.CONVERSATIONAL,
                                  "involves another person or team")
    if _QUESTION.search(body):
        return ClassifiedFeedback(comment, FeedbackClass.CONVERSATIONAL,
                                  "asks a question rather than requesting a change")
    if _TECHNICAL.search(body):
        return ClassifiedFeedback(comment, FeedbackClass.TECHNICAL,
                                  "concrete change to the code")
    if not body.strip():
        return ClassifiedFeedback(comment, FeedbackClass.AMBIGUOUS, "empty comment")
    return ClassifiedFeedback(comment, FeedbackClass.AMBIGUOUS,
                              "could not classify with confidence")


def triage(comments: list[ReviewComment],
           mode: OperatingMode = OperatingMode.SOLO) -> FeedbackTriage:
    """Split a round of feedback into 'agent fixes' and 'human handles'.

    In Solo Mode there is no colleague to consult, so a *conversational* comment is
    still the operator's own to answer — but questions and decisions remain theirs.
    Only genuinely ambiguous comments collapse into the technical bucket, and only
    because guessing costs nothing when the reviewer is the same person.
    """
    result = FeedbackTriage(mode=mode)
    for comment in comments:
        if comment.resolved:
            continue
        item = classify_comment(comment, mode)
        if item.klass is FeedbackClass.TECHNICAL:
            result.technical.append(item)
        elif item.klass is FeedbackClass.AMBIGUOUS and mode is OperatingMode.SOLO:
            # Solo: attempt it; the operator reviews the PR themselves anyway.
            result.technical.append(item)
        else:
            result.needs_human.append(item)
    return result


def findings_from(items: list[ClassifiedFeedback], review_cycle_id: str) -> list[Finding]:
    """Technical comments become blocking findings the developer must address."""
    return [Finding(review_cycle_id=review_cycle_id,
                    severity=FindingSeverity.BLOCKING,
                    source=FindingSource.HUMAN_REVIEW,
                    file=i.comment.file, line=i.comment.line,
                    message=f"{i.comment.author}: {i.comment.body}"[:500])
            for i in items]


def findings_from_ci(failing_checks: list[str], review_cycle_id: str) -> list[Finding]:
    """A red build is feedback like any other — same mechanism, different source."""
    return [Finding(review_cycle_id=review_cycle_id,
                    severity=FindingSeverity.BLOCKING, source=FindingSource.CI,
                    message=f"CI check failed: {check}"[:500])
            for check in failing_checks]


def draft_reply(items: list[ClassifiedFeedback], fixed: list[ClassifiedFeedback]) -> str:
    """A reply for the **human** to review, edit and send.

    ShellMate never posts this itself in Team Mode. It does not impersonate the
    developer: it reports what automation did and leaves the judgment to the person.
    """
    lines = ["Draft reply (review before sending — ShellMate will not post this):", ""]
    if fixed:
        lines.append("Addressed in the latest push:")
        for i in fixed:
            where = i.comment.file + (f":{i.comment.line}" if i.comment.line else "")
            lines.append(f"- {where or 'general'}: {i.comment.body[:120]}")
        lines.append("")
    if items:
        lines.append("Needs your decision:")
        for i in items:
            lines.append(f"- {i.comment.author}: {i.comment.body[:160]}")
            lines.append(f"  ({i.reason})")
    return "\n".join(lines)
