"""The Human Boundary, as one object (PLAN-v0.2 §1.3, Phase G).

Escalating was previously done in two places with slightly different code, which is
how a boundary quietly develops holes. Everything that stops for a human now goes
through here, so the invariants can be stated once and tested once:

* **An escalated Task holds no concurrency slot.** Waiting for a person is not work.
  A Task parked overnight must not stop the rest of the sprint.
* **Resolution returns to the exact state it left.** Not to the beginning — the
  branch, the ledger, the completed subtasks and the iteration counters all survive,
  so answering a question costs one prompt, not one re-run.
* **The human's answer reaches the agent.** Without it, "resume" means "try the same
  thing and escalate again", which is worse than not resuming at all.
* **Nothing is sent on the human's behalf.** A draft is stored and shown. Sending is
  an act of communication, and in Team Mode that is the boundary itself.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from shellmate.core import fsm
from shellmate.core.events import EventKind, PlatformEvent, utcnow
from shellmate.core.models import (
    EscalationReason,
    OperatingMode,
    TaskExecution,
    TaskExecutionState,
)
from shellmate.core.ports import Notification, StateStore
from shellmate.services.bus import EventBus
from shellmate.services.notify import Notifier

log = logging.getLogger(__name__)

T = TaskExecutionState

#: Where a Task goes when a human resolves it, if the state it left is not one the
#: coordinator can resume into. AWAITING_MERGE is the safe landing: it is a wait
#: state, so it holds no slot, and the next tick re-observes the PR.
_FALLBACK_RESUME = T.READY

#: Reasons where "resolved" plausibly means "I did the thing myself" — merging,
#: replying to a colleague. Resuming these into the previous *working* state would
#: make ShellMate redo work the human just did.
_HUMAN_DID_IT = frozenset({
    EscalationReason.MERGE_AUTHORITY,
    EscalationReason.NEEDS_HUMAN_TO_HUMAN,
})

HUMAN_READABLE = {
    EscalationReason.NEEDS_HUMAN_DECISION: "a decision only you can make",
    EscalationReason.NEEDS_HUMAN_TO_HUMAN: "a reply to another person",
    EscalationReason.AMBIGUOUS_REQUIREMENT: "the requirement is ambiguous",
    EscalationReason.REVIEW_ITERATIONS_EXHAUSTED: "review is not converging",
    EscalationReason.PR_ITERATIONS_EXHAUSTED: "PR feedback is not converging",
    EscalationReason.MERGE_AUTHORITY: "ready to merge — that button is yours",
    EscalationReason.POLICY_BLOCK: "policy forbids continuing",
    EscalationReason.UNRECOVERABLE_ERROR: "an error retrying cannot fix",
}


@dataclass
class InboxItem:
    """One thing waiting on the human, with enough context to act without digging."""

    execution: TaskExecution
    reason: EscalationReason
    summary: str
    detail: str
    draft: str = ""
    branch: str = ""
    pr_url: str = ""

    @property
    def id(self) -> str:
        return self.execution.id

    @property
    def title(self) -> str:
        return self.execution.title or self.execution.external_task_id


class EscalationService:
    def __init__(self, store: StateStore, bus: EventBus,
                 notifier: Notifier | None = None) -> None:
        self.store = store
        self.bus = bus
        self.notifier = notifier

    # -- raising -----------------------------------------------------------
    async def raise_for(self, tx: TaskExecution, reason: EscalationReason,
                        detail: str, draft: str = "",
                        mode: OperatingMode = OperatingMode.SOLO) -> TaskExecution:
        """Stop this Task and record why. Idempotent — re-raising keeps the first
        state_before_escalation, so repeated ticks cannot lose where to return to."""
        if tx.state is T.NEEDS_HUMAN:
            if detail and detail != tx.escalation_detail:
                tx.escalation_detail = detail[:1000]
                await self.store.upsert_task_execution(tx)
            return tx

        old = tx.state
        tx.state_before_escalation = old
        tx.escalation_reason = reason
        tx.escalation_detail = detail[:1000]
        tx.escalation_draft = draft[:4000]
        tx.escalated_at = utcnow()
        tx.resumed_at = None
        tx.state = fsm.transition_task(old, T.NEEDS_HUMAN)
        await self.store.upsert_task_execution(tx)

        await self.bus.publish(PlatformEvent(
            kind=EventKind.TASK_EXEC_STATE, project_id=tx.project_id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "from": old.value, "to": T.NEEDS_HUMAN.value, "note": detail[:200]}))
        await self.bus.publish(PlatformEvent(
            kind=EventKind.HUMAN_INTERVENTION_REQUIRED, project_id=tx.project_id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "reason": reason.value, "detail": detail[:500],
                  "draft": draft[:2000], "mode": mode.value,
                  "from_state": old.value}))
        if self.notifier:
            await self.notifier.notify(Notification(
                kind="question",
                text=self._message(tx, reason, detail, draft, mode)))
        log.info("escalated %s: %s", tx.external_task_id, reason.value)
        return tx

    def _message(self, tx: TaskExecution, reason: EscalationReason, detail: str,
                 draft: str, mode: OperatingMode) -> str:
        lines = [f"⏸ {tx.title or tx.external_task_id} — {HUMAN_READABLE[reason]}",
                 detail[:400]]
        if tx.branch:
            lines.append(f"branch: {tx.branch}")
        if tx.pr_url:
            lines.append(tx.pr_url)
        if draft:
            lines += ["", "Suggested reply (not sent):", draft[:600]]
        lines.append(f"resume with: shellmate needs-me resolve {tx.id} --note \"...\"")
        return "\n".join(lines)

    async def note_needed(self, tx: TaskExecution, reason: EscalationReason,
                          detail: str, notice: str = "") -> None:
        """Record that a human is needed, **without** stopping the Task.

        `AWAITING_MERGE` is the case this exists for. The human merging in their
        browser is enough — demanding `needs-me resolve` on top would be busywork —
        but it is still an intervention, and by far the most common one. Left
        unrecorded, every sprint report would claim ShellMate needed nobody while
        every task sat waiting for someone to press a button.
        """
        tx.escalation_reason = reason
        tx.escalation_detail = detail[:1000]
        tx.escalated_at = utcnow()
        await self.store.upsert_task_execution(tx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.HUMAN_INTERVENTION_REQUIRED, project_id=tx.project_id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "reason": reason.value, "detail": detail[:500],
                  "blocking": False, "pr_url": tx.pr_url or ""}))
        if self.notifier:
            await self.notifier.notify(Notification(
                kind="done",
                text=notice or (f"✅ {tx.title or tx.external_task_id} is ready to merge"
                                + (f"\n{tx.pr_url}" if tx.pr_url else ""))))

    # -- resolving ---------------------------------------------------------
    async def resolve(self, tx: TaskExecution, note: str = "",
                      resume_to: TaskExecutionState | None = None) -> TaskExecution:
        """Hand the Task back to ShellMate.

        ``note`` is what the human said. It is stored on the execution and injected
        into the next agent prompt by the coordinator — resuming without it would
        walk straight back into the same wall.
        """
        # BLOCKED as well as NEEDS_HUMAN: a paused Task is also one waiting on you,
        # and needing a second verb to un-pause would be a distinction the operator
        # has no reason to care about. BLOCKED leads only to READY, so it re-enters
        # the sprint at the top of the loop and the orchestrator decides the rest.
        if tx.state not in (T.NEEDS_HUMAN, T.BLOCKED):
            return tx
        if tx.state is T.BLOCKED:
            tx.human_note = note[:2000] or tx.human_note
            tx.state = fsm.transition_task(T.BLOCKED, T.READY)
            tx.state_before_escalation = None
            await self.store.upsert_task_execution(tx)
            await self.bus.publish(PlatformEvent(
                kind=EventKind.TASK_EXEC_STATE, project_id=tx.project_id,
                data={"task_execution_id": tx.id,
                      "external_task_id": tx.external_task_id,
                      "from": T.BLOCKED.value, "to": T.READY.value,
                      "note": f"resumed by human: {note[:120]}"}))
            return tx

        target = resume_to or self._resume_target(tx)
        if not fsm.can_task(T.NEEDS_HUMAN, target):
            log.warning("cannot resume %s into %s; using %s",
                        tx.id, target.value, _FALLBACK_RESUME.value)
            target = _FALLBACK_RESUME

        reason = tx.escalation_reason
        tx.human_note = note[:2000]
        tx.resumed_at = utcnow()
        if reason is EscalationReason.POLICY_BLOCK:
            # This is the approval gate, and resolving it *is* the approval. Without
            # recording that, the next tick would reach the same gate and ask again,
            # so "yes" would produce an identical prompt rather than a push — an
            # approval loop, which is worse than no gate at all because it looks
            # like it is working.
            tx.publish_approved = True
        tx.state = fsm.transition_task(T.NEEDS_HUMAN, target)
        # Keep the reason and detail: the retro counts interventions from events, but
        # a person reading the row later deserves to know what happened here.
        tx.state_before_escalation = None
        await self.store.upsert_task_execution(tx)

        await self.bus.publish(PlatformEvent(
            kind=EventKind.HUMAN_INTERVENTION_RESOLVED, project_id=tx.project_id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "reason": reason.value if reason else "",
                  "resumed_to": target.value, "note": note[:500]}))
        await self.bus.publish(PlatformEvent(
            kind=EventKind.TASK_EXEC_STATE, project_id=tx.project_id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "from": T.NEEDS_HUMAN.value, "to": target.value,
                  "note": f"resolved by human: {note[:120]}"}))
        return tx

    def _resume_target(self, tx: TaskExecution) -> TaskExecutionState:
        prior = tx.state_before_escalation
        if tx.escalation_reason in _HUMAN_DID_IT:
            # The human merged, or replied to their colleague. Re-observe rather than
            # redo: the next tick reads the PR and finds out what actually happened.
            return (T.IN_PR_REVIEW if (tx.published_branch or tx.pr_url)
                    else _FALLBACK_RESUME)
        if prior is None:
            return _FALLBACK_RESUME
        if prior in fsm.TASK_TERMINAL_STATES:
            return _FALLBACK_RESUME
        return prior

    async def pause(self, tx: TaskExecution, note: str = "") -> TaskExecution:
        """Park a Task. Reversible, unlike cancel.

        The gap this fills: cancel is terminal and resolve only works at the
        boundary, so "leave this one alone for now, I will come back to it" had no
        expression — an operator wanting to watch one task through the pipeline had
        to destroy the other one.

        BLOCKED is the right state and already existed: it is a *wait* state, so a
        paused Task holds no sprint slot, and the only way out of it is back to
        READY. Nothing is undone — the branch, the worktree and the ledger are
        exactly as the agent left them.
        """
        if tx.state in fsm.TASK_TERMINAL_STATES or tx.state is T.BLOCKED:
            return tx
        before = tx.state
        tx.human_note = note[:2000]
        # Remembered so resuming can say what was interrupted. Reusing the
        # escalation field would be a lie: nothing escalated, a human chose this.
        tx.state_before_escalation = before
        tx.state = fsm.transition_task(before, T.BLOCKED)
        await self.store.upsert_task_execution(tx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.TASK_EXEC_STATE, project_id=tx.project_id,
            data={"task_execution_id": tx.id, "external_task_id": tx.external_task_id,
                  "from": before.value, "to": T.BLOCKED.value,
                  "note": f"paused by human: {note[:120]}"}))
        return tx

    async def cancel(self, tx: TaskExecution, note: str = "") -> TaskExecution:
        """The human decided this Task should not continue. Their call, not ours."""
        tx.human_note = note[:2000]
        tx.state = fsm.transition_task(tx.state, T.CANCELLED)
        await self.store.upsert_task_execution(tx)
        await self.bus.publish(PlatformEvent(
            kind=EventKind.HUMAN_INTERVENTION_RESOLVED, project_id=tx.project_id,
            data={"task_execution_id": tx.id, "resumed_to": T.CANCELLED.value,
                  "note": note[:500]}))
        return tx

    # -- reading -----------------------------------------------------------
    async def inbox(self, project_id: str | None = None) -> list[InboxItem]:
        """Everything waiting on a human, oldest first — the order you should work.

        `AWAITING_MERGE` belongs here even though it is not `NEEDS_HUMAN`. The
        distinction matters to the state machine and not at all to the person: a task
        sitting on your merge button is a task waiting on you. An inbox that said
        "nothing needs you" while three PRs waited would be worse than no inbox.
        """
        executions = await self.store.list_task_executions(
            states=[T.NEEDS_HUMAN, T.AWAITING_MERGE])
        items = [
            InboxItem(execution=tx,
                      reason=tx.escalation_reason or EscalationReason.NEEDS_HUMAN_DECISION,
                      summary=HUMAN_READABLE.get(
                          tx.escalation_reason or EscalationReason.NEEDS_HUMAN_DECISION,
                          "needs you"),
                      detail=tx.escalation_detail, draft=tx.escalation_draft,
                      branch=tx.branch or "", pr_url=tx.pr_url or "")
            for tx in executions
            if project_id is None or tx.project_id == project_id]
        items.sort(key=lambda i: i.execution.escalated_at or i.execution.created_at)
        return items

    async def get(self, execution_id: str) -> TaskExecution | None:
        return await self.store.get_task_execution(execution_id)


def prompt_suffix(tx: TaskExecution) -> str:
    """The human's answer, formatted for the next agent prompt.

    Marked as authoritative on purpose: the agent has already tried its own reading
    of the task and got stuck, so the human's words must outrank the description it
    was working from.
    """
    if not tx.human_note.strip():
        return ""
    return ("\n\n---\n\n## Guidance from the human (authoritative)\n\n"
            f"{tx.human_note}\n\n"
            "This overrides your earlier interpretation. Follow it.")
