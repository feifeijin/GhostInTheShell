# ADR-0014: Under Scrum orchestration, the `tasks` table is a work-order queue

Status: accepted · Date: 2026-08-08 · Qualifies ADR-0011

## Context

ADR-0011 says ShellMate stores no Scrum entities. But a `Run` has a foreign key to the v0.1
`tasks` table, and Scrum-driven Runs need rows there. Read carelessly, that looks like the
violation ADR-0011 exists to prevent.

## Decision

Name the distinction rather than paper over it.

The v0.1 `tasks` table is a **work-order queue**: "run the developer agent on subtask 3",
"run the reviewer", "fix these findings". Under Scrum orchestration its rows are

- **derived** from provider data each time they are created,
- **disposable** — nothing reads them after the Run ends,
- **never a backlog** — never listed as one, never edited by a human,
- **many per external Task** — one Task typically produces five or six.

No Scrum concept is stored. Priority, scope, ordering and acceptance criteria are re-read
from the provider every tick and are never persisted as truth.

## Alternatives considered

**Make `Run.task_id` nullable.** Cleaner in principle. It requires an SQLite table rebuild to
drop a foreign key, on a schema that already carries production data, to remove a row that
costs nothing. Deferred, not rejected — if the confusion proves persistent, this is the fix.

**Rename the table.** The honest option, and the right one eventually. Left for a version
that is already migrating the schema for other reasons; a migration whose only purpose is
vocabulary is hard to justify against the risk.

## Consequences

Anyone reading `store.list_tasks()` under Scrum orchestration will see rows like
`[developer] Add a Tools link` and could mistake them for a backlog. The mitigation is this
ADR, the module docstring in `services/orchestrator.py`, and the `[role]` prefix that makes
a work order visibly not a work item.

If a future surface starts *displaying* those rows to users as tasks, that is the moment
this decision has failed and the rename becomes urgent.
