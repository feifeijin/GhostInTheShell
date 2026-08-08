"""Ordered subtask sequencing.

The human's `order` is authoritative and is never inferred, reordered or used to
derive dependencies (PLAN-v0.2 §1.2). This module answers one question — *what is
the next unit of developer work for this Task?* — and encodes the implicit-single-
subtask rule (ADR-0008) so every caller sees one shape.
"""

from __future__ import annotations

import logging

from shellmate.core.models import TaskExecution
from shellmate.core.scrum import SubtaskRef, TaskProviderState, normalize_subtasks

log = logging.getLogger(__name__)


def next_subtask(tx: TaskExecution,
                 subtasks: list[SubtaskRef]) -> SubtaskRef | None:
    """The next subtask to execute, or None when the Task's work is finished.

    ``None`` is returned both for a Task with no subtasks *after* its single
    implicit unit is done, and for a Task whose declared subtasks are all complete.
    Callers therefore treat None uniformly as "ready for review".
    """
    ordered = normalize_subtasks(subtasks)
    if not ordered:
        # Implicit single subtask: done once anything has been completed for it.
        return None if tx.completed_subtask_ids else _IMPLICIT

    done = set(tx.completed_subtask_ids)
    for sub in ordered:
        if sub.id in done:
            continue
        if sub.state is TaskProviderState.DONE:
            # The human marked it done in the tracker while we were working. Respect
            # that rather than redoing it — the tracker is the system of record.
            log.info("subtask %s already done in the tracker; skipping", sub.id)
            continue
        return sub
    return None


def remaining_count(tx: TaskExecution, subtasks: list[SubtaskRef]) -> int:
    ordered = normalize_subtasks(subtasks)
    if not ordered:
        return 0 if tx.completed_subtask_ids else 1
    done = set(tx.completed_subtask_ids)
    return sum(1 for s in ordered
               if s.id not in done and s.state is not TaskProviderState.DONE)


def mark_complete(tx: TaskExecution, subtask: SubtaskRef | None) -> TaskExecution:
    """Record a finished unit of work. Idempotent."""
    sub_id = subtask.id if subtask is not None else IMPLICIT_ID
    if sub_id not in tx.completed_subtask_ids:
        tx.completed_subtask_ids = [*tx.completed_subtask_ids, sub_id]
    tx.current_subtask_order = subtask.order if subtask is not None else None
    return tx


IMPLICIT_ID = "__implicit__"

# A Task with no declared subtasks is executed as exactly one implicit subtask, so
# the developer path never needs an "if this task has subtasks" branch.
_IMPLICIT = SubtaskRef(id=IMPLICIT_ID, task_id="", order=1, title="",
                       description="", state=TaskProviderState.READY)


def is_implicit(subtask: SubtaskRef | None) -> bool:
    return subtask is not None and subtask.id == IMPLICIT_ID


def for_prompt(subtask: SubtaskRef | None) -> SubtaskRef | None:
    """The subtask to show the developer — the implicit one is an internal device
    and must not appear in a prompt as a real subtask."""
    return None if (subtask is None or is_implicit(subtask)) else subtask
