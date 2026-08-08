# ADR-0004: A code review is a Run with `role=reviewer`, not a new kind of thing

Status: accepted · Date: 2026-08-08

## Context

v0.2 needs an AI reviewer. The obvious options were a separate "review" subsystem, a
different adapter, or reusing the Run machinery with a role attached.

## Decision

A role is **prompt composition plus policy**. Nothing else. `AgentRole.REVIEWER` selects a
different system prompt and a read-mostly permission mode; it uses the same adapter, the
same Run FSM, the same supervisor.

## Consequences

The reviewer inherits, for free, everything v0.1 spent months getting right: quota
detection, wait-and-resume, checkpointing, crash adoption, transcripts, cost accounting.
A reviewer that hits the quota wall mid-review waits and resumes like anything else. A
separate review subsystem would have had to re-earn all of that, badly.

One deliberate asymmetry: the reviewer's prompt **excludes the developer's ledger**. Handing
a reviewer the developer's own account of what it did and why invites agreement. The
reviewer gets the goal, the acceptance criteria and the diff, and is told to read the code.
Whether this actually reduces rubber-stamping is measurable — approval-rate-by-iteration is
in the Retro Draft, and near-100% first-pass approval means the loop is theatre and should
be reconsidered rather than tuned.

If roles later need genuinely different runtimes, this decision is cheap to reverse: the
seam is already the adapter port.
