# ADR-0008: A Task with no Subtasks is executed as one implicit Subtask

Status: accepted · Date: 2026-08-08

## Context

Some trackers decompose work into ordered children; most Tasks in most sprints have none.
Handling both shapes with `if task.has_subtasks:` would duplicate the developer dispatch
path, the completion accounting and the prompt composition — three places to forget one of.

## Decision

`subtasks.next_subtask()` returns a synthetic subtask for a Task with no declared children,
and `None` once that single unit is done. Callers therefore see exactly one shape: *"here is
the next unit of work, or nothing left to do."*

`subtasks.for_prompt()` hides the implicit subtask from the agent, because it is an internal
device and telling an agent it is working on "subtask 1 of 1" is noise.

## Consequences

One code path instead of two, and the human's `order` remains authoritative in both cases —
ShellMate never infers ordering, never reorders, and never derives dependencies from it.

A subtask the tracker has already marked done is skipped rather than redone, which follows
from ADR-0011: the tracker is the truth about what still needs doing.
