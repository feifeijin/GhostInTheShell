"""Run state machine: the legal-transition table and its guard.

The supervisor may only move runs along these edges. Illegal transitions raise —
a bug in control logic must never be silently persisted.
"""

from __future__ import annotations

from shellmate.core.models import RunState, SprintExecutionState, TaskExecutionState

S = RunState

TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    S.QUEUED: frozenset({S.PREPARING, S.CANCELLED}),
    S.PREPARING: frozenset({S.RUNNING, S.FAILED, S.CANCELLED, S.ADOPTING}),
    S.RUNNING: frozenset({S.WAITING_QUOTA, S.WAITING_APPROVAL, S.WAITING_INPUT, S.PAUSED,
                          S.FINALIZING, S.FAILED, S.CANCELLED, S.ADOPTING}),
    S.WAITING_QUOTA: frozenset({S.RESUMING, S.PAUSED, S.CANCELLED, S.ADOPTING}),
    # WAITING_APPROVAL -> PUBLISHING is the granted path, and -> COMPLETED the
    # denied one: refusing to publish is not a failure, it is a decision, and the
    # branch is still there for the human who made it.
    S.WAITING_APPROVAL: frozenset({S.RESUMING, S.PUBLISHING, S.COMPLETED, S.PAUSED,
                                   S.CANCELLED, S.ADOPTING}),
    S.WAITING_INPUT: frozenset({S.RESUMING, S.PAUSED, S.CANCELLED, S.ADOPTING}),
    S.PAUSED: frozenset({S.RESUMING, S.CANCELLED, S.ADOPTING}),
    S.RESUMING: frozenset({S.RUNNING, S.WAITING_QUOTA, S.FAILED, S.CANCELLED, S.ADOPTING}),
    S.FINALIZING: frozenset({S.COMPLETED, S.PUBLISHING, S.WAITING_APPROVAL, S.RUNNING,
                             S.FAILED, S.CANCELLED, S.ADOPTING}),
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


# ── v0.2: Task execution FSM ────────────────────────────────────────────────
# One layer above the Run FSM. A Task execution spans many Runs (developer,
# reviewer, fix) and owns the branch; the Run FSM below it is unchanged.

T = TaskExecutionState

TASK_TRANSITIONS: dict[TaskExecutionState, frozenset[TaskExecutionState]] = {
    T.DISCOVERED: frozenset({T.READY, T.BLOCKED, T.CANCELLED}),
    T.READY: frozenset({T.IN_PROGRESS, T.BLOCKED, T.CANCELLED, T.NEEDS_HUMAN}),
    # IN_PROGRESS self-edge: the next ordered Subtask of the same Task.
    # Every working state also has an edge back to READY. That is the **restart
    # requeue** (PLAN-v0.2 §6.6): a daemon crash can leave a Task marked as working
    # with no Run behind it, and such a Task would otherwise hold a concurrency slot
    # forever. Requeueing is safe because nothing is thrown away — the branch,
    # completed subtasks and iteration counters all live on the TaskExecution, so the
    # next dispatch resumes rather than restarts. Only the orchestrator's adoption
    # path should use these edges.
    T.IN_PROGRESS: frozenset({T.IN_PROGRESS, T.IN_REVIEW, T.READY, T.NEEDS_HUMAN,
                              T.BLOCKED, T.CANCELLED}),
    T.IN_REVIEW: frozenset({T.REWORK, T.PUBLISHING, T.READY, T.NEEDS_HUMAN, T.BLOCKED,
                            T.CANCELLED}),
    T.REWORK: frozenset({T.IN_REVIEW, T.READY, T.NEEDS_HUMAN, T.BLOCKED, T.CANCELLED}),
    # PUBLISHING self-edge: transient push/PR failure retried with backoff.
    T.PUBLISHING: frozenset({T.PUBLISHING, T.IN_PR_REVIEW, T.READY, T.NEEDS_HUMAN,
                             T.BLOCKED, T.CANCELLED}),
    # IN_PR_REVIEW -> DONE: a human merged the PR while we were still polling it.
    # There is no intermediate state to pass through — the work is simply over, and
    # refusing the transition would strand the Task in review of a merged branch.
    T.IN_PR_REVIEW: frozenset({T.PR_REWORK, T.AWAITING_MERGE, T.MERGING, T.DONE,
                               T.NEEDS_HUMAN, T.BLOCKED, T.CANCELLED}),
    T.PR_REWORK: frozenset({T.IN_PR_REVIEW, T.READY, T.NEEDS_HUMAN, T.BLOCKED,
                            T.CANCELLED}),
    T.AWAITING_MERGE: frozenset({T.MERGING, T.DONE, T.NEEDS_HUMAN, T.CANCELLED}),
    T.MERGING: frozenset({T.DONE, T.READY, T.NEEDS_HUMAN, T.BLOCKED, T.CANCELLED}),
    # NEEDS_HUMAN returns to whatever it left; the coordinator supplies the target.
    T.NEEDS_HUMAN: frozenset({T.READY, T.IN_PROGRESS, T.IN_REVIEW, T.REWORK,
                              T.PUBLISHING, T.IN_PR_REVIEW, T.PR_REWORK,
                              T.AWAITING_MERGE, T.MERGING, T.BLOCKED, T.CANCELLED}),
    T.DONE: frozenset(),
    T.BLOCKED: frozenset({T.READY, T.CANCELLED}),   # a human may unblock and retry
    T.CANCELLED: frozenset(),
}

TASK_TERMINAL_STATES: frozenset[TaskExecutionState] = frozenset(
    {T.DONE, T.CANCELLED})

# States where a Task is waiting on something outside ShellMate's control. Like
# WAITING_QUOTA in the Run FSM, these must NOT hold a concurrency slot — a Task
# parked for a human decision must not stop the rest of the Sprint (PLAN-v0.2 §3.2).
TASK_WAIT_STATES: frozenset[TaskExecutionState] = frozenset(
    {T.NEEDS_HUMAN, T.AWAITING_MERGE, T.IN_PR_REVIEW, T.BLOCKED})

# States in which ShellMate is actively spending quota on this Task.
TASK_WORKING_STATES: frozenset[TaskExecutionState] = frozenset(
    {T.IN_PROGRESS, T.IN_REVIEW, T.REWORK, T.PUBLISHING, T.PR_REWORK, T.MERGING})


def can_task(current: TaskExecutionState, new: TaskExecutionState) -> bool:
    return new in TASK_TRANSITIONS[current]


def transition_task(current: TaskExecutionState,
                    new: TaskExecutionState) -> TaskExecutionState:
    if not can_task(current, new):
        raise IllegalTransition(current, new)
    return new


# ── v0.2: Sprint execution FSM ──────────────────────────────────────────────
# ShellMate's session over an external sprint. The sprint's own status belongs
# to the tracker and is never written here.

X = SprintExecutionState

SPRINT_TRANSITIONS: dict[SprintExecutionState, frozenset[SprintExecutionState]] = {
    X.IDLE: frozenset({X.ACTIVE, X.CLOSED}),
    X.ACTIVE: frozenset({X.PAUSED, X.REPORTING, X.CLOSED}),
    X.PAUSED: frozenset({X.ACTIVE, X.CLOSED}),
    X.REPORTING: frozenset({X.CLOSED, X.ACTIVE}),  # back to ACTIVE if a task reopens
    X.CLOSED: frozenset(),
}

SPRINT_TERMINAL_STATES: frozenset[SprintExecutionState] = frozenset({X.CLOSED})


def can_sprint(current: SprintExecutionState, new: SprintExecutionState) -> bool:
    return new in SPRINT_TRANSITIONS[current]


def transition_sprint(current: SprintExecutionState,
                      new: SprintExecutionState) -> SprintExecutionState:
    if not can_sprint(current, new):
        raise IllegalTransition(current, new)
    return new
