# ADR-0013: A file-based Scrum provider for Solo Mode and for every test

Status: accepted · Date: 2026-08-08

## Context

`ScrumProvider` needs at least one implementation before Azure DevOps exists, and the whole
test suite needs a provider that does not require a network, an account or a fixture server.

## Decision

`FileScrumProvider` reads `.shellmate/sprint.yaml` from the project repository. The human
writes it; ShellMate reads it and **never writes it**. `report_status` is a deliberate no-op
rather than a raise — a provider that cannot write should be quiet about it, not fatal.

Because the file is version-controlled and hand-edited, ADR-0011 holds even with no
enterprise tracker present: the human is still the author of the plan, and `git log` on that
file is the planning history.

`project_path` is optional so one instance can serve several projects — the daemon builds
providers by name before it knows which projects exist, and an enterprise tracker really is
one instance for many repositories. The file provider learns its path from the
`project_ref` passed to `get_active_sprint`.

## Consequences

A project with no sprint file simply has no sprint. That is an ordinary state — most
repositories are not being run as sprints — not an error, and the orchestrator treats it as
"nothing to do this tick".

Solo Mode gets a real, usable workflow with zero external dependencies: write the YAML,
`shellmate daemon run`, come back later.

The same provider is what the acceptance test drives, so the file format is exercised by the
most demanding test in the suite rather than by a toy fixture.
