# ADR-0006: Sprint-level concurrency and quota budgeting

Status: accepted · Date: 2026-08-08

## Context

Running three Tasks in parallel burns quota three times faster, and the wall then stalls the
entire sprint at once instead of one task at a time. Parallelism, the obvious throughput
lever, is also the fastest route to the exact failure ShellMate was built to avoid.

## Decision

Three mechanisms, all at the sprint level:

1. **`max_concurrent_tasks`, default 2.** Low on purpose. Throughput here is bounded by the
   quota window, not by the number of agents.
2. **A sprint budget that pauses dispatch rather than failing tasks.** Killing work already
   paid for to save money is the wrong trade; in-flight Tasks finish, new ones do not start.
3. **Quota-aware dispatch.** If any provider has hit a wall whose reset is still in the
   future, no *new* Task starts. In-flight Tasks are untouched — their supervisors already
   know how to wait and resume.

A Task in a waiting state (`NEEDS_HUMAN`, `AWAITING_MERGE`, `IN_PR_REVIEW`, `BLOCKED`) holds
**no** concurrency slot. Waiting for a person is not work.

## Consequences

A half-done Task is more expensive than an unstarted one: it holds a branch, a worktree and
a half-written ledger, and the context to resume it must be rebuilt. Declining to start is
therefore the conservative choice even though it looks like idleness.

The `_settled` condition used by the acceptance test follows from the same rule: a sprint
where every Task is terminal *or waiting on a human* is finished as far as ShellMate is
concerned, and should report rather than spin.
