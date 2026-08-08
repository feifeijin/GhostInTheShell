# ADR-0010: ShellMate does not create, split or reprioritise work

Status: accepted · Date: 2026-08-08

## Context

The tempting next feature is always "let the agent break this Task down" or "let it file a
follow-up ticket for the thing it noticed". Every agent framework arrives here eventually.

## Decision

No. Planning belongs to the human, in their tracker.

As of ADR-0011 this is no longer a rule anyone has to remember — it is **structurally
impossible**. There is no Sprint, Task or Subtask table to write to, and `ScrumProvider`
has exactly one write verb (`report_status`), scoped to execution facts: "in progress",
"PR opened: <url>", "blocked: awaiting decision".

## Consequences

An agent that notices a real problem outside its Task cannot act on it. That is a genuine
loss, and the right channel for it is the escalation inbox — a human is told, and decides
whether it becomes work.

The pressure to relax this will recur. The answer, each time, is that a system which can
create its own work has no upper bound a human controls, and the whole product thesis is
that the human keeps the planning end.
