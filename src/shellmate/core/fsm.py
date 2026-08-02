"""Run state machine: the legal-transition table and its guard.

The supervisor may only move runs along these edges. Illegal transitions raise —
a bug in control logic must never be silently persisted.
"""

from __future__ import annotations

from shellmate.core.models import RunState

S = RunState

TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    S.QUEUED: frozenset({S.PREPARING, S.CANCELLED}),
    S.PREPARING: frozenset({S.RUNNING, S.FAILED, S.CANCELLED, S.ADOPTING}),
    S.RUNNING: frozenset({S.WAITING_QUOTA, S.WAITING_APPROVAL, S.WAITING_INPUT, S.PAUSED,
                          S.FINALIZING, S.FAILED, S.CANCELLED, S.ADOPTING}),
    S.WAITING_QUOTA: frozenset({S.RESUMING, S.PAUSED, S.CANCELLED, S.ADOPTING}),
    S.WAITING_APPROVAL: frozenset({S.RESUMING, S.PAUSED, S.CANCELLED, S.ADOPTING}),
    S.WAITING_INPUT: frozenset({S.RESUMING, S.PAUSED, S.CANCELLED, S.ADOPTING}),
    S.PAUSED: frozenset({S.RESUMING, S.CANCELLED, S.ADOPTING}),
    S.RESUMING: frozenset({S.RUNNING, S.WAITING_QUOTA, S.FAILED, S.CANCELLED, S.ADOPTING}),
    S.FINALIZING: frozenset({S.COMPLETED, S.PUBLISHING, S.RUNNING, S.FAILED, S.CANCELLED,
                             S.ADOPTING}),
    # PUBLISHING retries itself on transient network failure (self-edge), and can
    # loop back to RUNNING when a remote check fails (the v0.3 CI feedback path).
    S.PUBLISHING: frozenset({S.COMPLETED, S.PUBLISHING, S.RUNNING, S.FAILED, S.CANCELLED,
                             S.ADOPTING}),
    S.ADOPTING: frozenset({S.RUNNING, S.RESUMING, S.WAITING_QUOTA, S.WAITING_APPROVAL,
                           S.WAITING_INPUT, S.PAUSED, S.FINALIZING, S.PUBLISHING,
                           S.FAILED, S.CANCELLED}),
    S.COMPLETED: frozenset(),
    S.FAILED: frozenset({S.QUEUED}),  # retry policy may requeue
    S.CANCELLED: frozenset(),
}

TERMINAL_STATES: frozenset[RunState] = frozenset({S.COMPLETED, S.FAILED, S.CANCELLED})
WAIT_STATES: frozenset[RunState] = frozenset({S.WAITING_QUOTA, S.WAITING_APPROVAL,
                                              S.WAITING_INPUT, S.PAUSED})
# States a daemon restart must adopt (anything in-flight).
ADOPTABLE_STATES: frozenset[RunState] = frozenset(TRANSITIONS) - TERMINAL_STATES - {S.QUEUED}


class IllegalTransition(Exception):
    def __init__(self, current: RunState, new: RunState) -> None:
        super().__init__(f"illegal run transition: {current.value} -> {new.value}")
        self.current = current
        self.new = new


def can(current: RunState, new: RunState) -> bool:
    return new in TRANSITIONS[current]


def transition(current: RunState, new: RunState) -> RunState:
    """Validate and return the new state; raise IllegalTransition otherwise."""
    if not can(current, new):
        raise IllegalTransition(current, new)
    return new
