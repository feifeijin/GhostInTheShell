# ADR-0011: ShellMate is never the system of record for Scrum entities

Status: accepted · Date: 2026-08-08 · **The defining constraint of v0.2**

## Context

The first v0.2 draft had `sprints`, `tasks` and `subtasks` tables. It was the obvious design
and it was wrong.

A tool that stores its own copy of the sprint becomes a second place where the truth lives.
Two truths diverge — always, and usually at the worst moment. Worse, it puts ShellMate in
competition with Jira, Azure DevOps and Linear, a competition it would lose and should not
enter. Nobody wants a third backlog.

## Decision

**Sprint, Task, Subtask, priority, dependency and acceptance criteria belong to the external
provider. ShellMate reads them through `ScrumProvider` and persists only *execution* records
keyed by external identity.**

```
EXTERNAL (system of record)            SHELLMATE (execution plane)
Sprint, goal, dates        ──read──▶   SprintExecution
Task, priority, criteria   ──read──▶   TaskExecution  (FSM, branch, worktree, PR, iterations)
Subtask, order             ──read──▶   (drives execution order only)
                           ◀─status─   optional write-back: state, PR link
```

Everything in `core/scrum.py` is a frozen value object fetched per tick — never an entity,
never migrated, never edited. Provider state is re-read every tick and is authoritative:
a priority change in the tracker at 3am takes effect on the next tick.

Adding a create/update/delete verb to `ScrumProvider` would violate this ADR. If a future
need seems to require one, the answer is a human action, not a new verb.

## Consequences

**Disappearance is not deletion.** A Task that leaves the sprint mid-flight has real work on
a real branch. If it produced nothing it is cancelled quietly; if it owns a branch it
escalates, with the branch name in the message. Losing an hour of agent work silently is
forgiven exactly once.

**One concession, named honestly (see ADR-0014).** A Run still needs a row in the v0.1
`tasks` table. Under Scrum orchestration those rows are *work orders* — derived from
provider data, disposable, never shown as a backlog, never edited by a human. One external
Task produces many. No Scrum concept is stored; only the execution of one.

**The cost:** every tick makes provider calls, and an unreachable tracker means a tick that
learns nothing. That is acceptable — a tick that learns nothing simply tries again — and it
is far cheaper than two divergent backlogs.
