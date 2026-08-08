# ADR-0003: The branch and worktree belong to the Task execution, not the Run

Status: accepted · Date: 2026-08-08 · Supersedes part of ADR-0001 (v0.1 §5)

## Context

v0.1's rule was clean: one Run = one branch = one pull request. It held because a Run was
the whole unit of work.

Scrum breaks it. A Task with three ordered Subtasks, two review-fix rounds and one PR fix is
**six Runs** that must produce **one** branch and **one** pull request. Keeping the v0.1 rule
would mean six branches and six PRs for one work item — unreviewable, and an insult to
whoever has to look at the repository afterwards.

## Decision

Worktree and branch ownership moves up one level, from `Run` to `TaskExecution`.

- `TaskWorkspace.ensure()` is idempotent: the first Run creates the worktree, every
  subsequent Run adopts it.
- The branch is named from the tracker — `agent/<sprint>/<task-id>-<slug>` — so it is
  traceable to the work item rather than to an internal id.
- One active Run per Task is enforced. Two agents in one worktree is the exact corruption
  worktree isolation exists to prevent.
- Publishing moves with it: a Run belonging to a Task execution never publishes itself
  (that gap was found in Phase I, after it had already opened a PR per subtask in a test).

The Run FSM is untouched. Only the question "whose worktree is this?" changed.

## Consequences

The v0.1 standalone path still works: a Run with no `task_execution_id` creates its own
worktree exactly as before, and every v0.1 test passes unchanged.

A worktree that has been moved onto a different branch now fails loudly instead of being
silently switched. That is deliberate — silently rewriting someone's checkout is worse than
stopping.

The cost is that "which branch is this Run on?" is no longer answerable from the Run alone.
That is the honest shape of the problem: several Runs really do share one branch.
